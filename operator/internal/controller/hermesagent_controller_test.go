// SPDX-License-Identifier: Apache-2.0

package controller

import (
	"context"
	"encoding/json"
	"errors"
	"slices"
	"strings"
	"testing"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"

	v1 "github.com/ackstorm/ach-agent/operator/api/v1alpha1"
	"github.com/ackstorm/ach-agent/operator/internal/host"
)

func hermesFixture() (v1.HermesProfile, v1.HermesAgent) {
	p := v1.HermesProfile{Spec: v1.HermesProfileSpec{
		Proxy:       v1.HermesProxySpec{Image: "ctl:0.8.13", ServiceAccountName: "sa"},
		Sandbox:     v1.HermesProfileSandboxSpec{OpenShell: v1.OpenShellSpec{Image: "hermes:1", Resources: &v1.SandboxResources{Memory: "2Gi"}}},
		Persistence: &v1.HermesPersistenceSpec{Volume: v1.WorkspaceVolumeSpec{}},
	}}
	h := v1.HermesAgent{ObjectMeta: metav1.ObjectMeta{Name: "h", Namespace: "ns", UID: "u1"}, Spec: v1.HermesAgentSpec{
		CapabilityServer: "standalone",
		Standalone: &v1.StandaloneSpec{Model: v1.StandaloneModelSpec{Name: "gpt", API: "openai", BaseURL: "https://llm.example/v1",
			Headers: map[string]v1.HeaderValue{"Authorization": {SecretKeyRef: &v1.SecretKeyRef{Name: "llm", Key: "token"}}}}},
		TTS:     &v1.HermesTTSSpec{Model: "tts", Voice: "Kore", Instructions: "calm", InstructionsMode: "inline"},
		Sandbox: &v1.HermesAgentSandboxSpec{OpenShell: &v1.AgentOpenShellSpec{Resources: &v1.SandboxResources{CPU: "1"}}},
	}}
	return p, h
}

func envOf(sts corev1.Container) map[string]corev1.EnvVar {
	out := map[string]corev1.EnvVar{}
	for _, e := range sts.Env {
		out[e.Name] = e
	}
	return out
}

func TestResolveHermesMergesSandboxAndPersistence(t *testing.T) {
	p, h := hermesFixture()
	r, err := resolveHermes(p, h)
	if err != nil {
		t.Fatal(err)
	}
	o := r.OpenShell
	if o.Image != "hermes:1" || o.Resources.CPU != "1" || o.Resources.Memory != "2Gi" || r.Persistence == nil {
		t.Fatalf("%+v", r)
	}
	h.Spec.Persistence, p.Spec.Persistence = nil, nil
	if _, err := resolveHermes(p, h); err == nil {
		t.Fatal("missing persistence must be refused")
	}
}

func TestResolveHermesRefusesNonOpenAIModel(t *testing.T) {
	p, h := hermesFixture()
	h.Spec.Standalone.Model.API = "anthropic"
	if _, err := resolveHermes(p, h); err == nil {
		t.Fatal("api anthropic must be refused")
	}
}

func TestHermesProxyEnvCarriesCapabilityAndSecretBindings(t *testing.T) {
	p, h := hermesFixture()
	r, err := resolveHermes(p, h)
	if err != nil {
		t.Fatal(err)
	}
	sts := buildHermesProxy(&h, r, hermesProxyEnv(&h, r, "{}", "", nil), "hash1")
	c := sts.Spec.Template.Spec.Containers[0]
	env := envOf(c)
	var capability map[string]any
	if err := json.Unmarshal([]byte(env["HERMES_CAPABILITY"].Value), &capability); err != nil || capability["server"] != "standalone" {
		t.Fatalf("capability %v %v", capability, err)
	}
	if ref := env["ACH_AGENT_MODEL_H0"].ValueFrom; ref == nil || ref.SecretKeyRef.Name != "llm" || ref.SecretKeyRef.Key != "token" {
		t.Fatalf("model header binding %+v", env["ACH_AGENT_MODEL_H0"])
	}
	var tts map[string]string
	_ = json.Unmarshal([]byte(env["HERMES_TTS"].Value), &tts)
	if tts["model"] != "tts" || tts["instructionsMode"] != "inline" {
		t.Fatalf("tts %v", tts)
	}
	if _, ok := env["HERMES_STT"]; ok {
		t.Fatal("no stt configured")
	}
	if c.Image != "ctl:0.8.13" || sts.Spec.Template.Spec.ServiceAccountName != "sa" ||
		sts.Spec.Template.Annotations[hermesConfigHashAnnotation] != "hash1" {
		t.Fatalf("image %s sa %s ann %v", c.Image, sts.Spec.Template.Spec.ServiceAccountName, sts.Spec.Template.Annotations)
	}
}

func TestHermesProxySecretRefsIncludeKeySecret(t *testing.T) {
	p, h := hermesFixture()
	r, err := resolveHermes(p, h)
	if err != nil {
		t.Fatal(err)
	}
	refs := hermesProxySecretRefs(&h, r)
	if !slices.Contains(refs[host.KeySecretName(string(h.UID))], host.KeySecretDataKey) || !slices.Contains(refs["llm"], "token") {
		t.Fatalf("refs %v", refs)
	}
}

func telegramFixture() (v1.HermesProfile, v1.HermesAgent) {
	p, h := hermesFixture()
	h.Spec.Channels = []v1.HermesChannelSpec{{Name: "tg", Type: "telegram", Telegram: &v1.HermesTelegramSpec{
		BotToken:     v1.ChannelTokenSpec{SecretRef: v1.SecretKeyRef{Name: "tg", Key: "token"}},
		AllowedUsers: []string{"1", "2"}, HomeChannel: "1"}}}
	return p, h
}

func TestTelegramTokenGoesToTheProxyOnly(t *testing.T) {
	p, h := telegramFixture()
	h.Spec.SecretRef = &v1.LocalObjectRef{Name: "extra"}
	r, err := resolveHermes(p, h)
	if err != nil {
		t.Fatal(err)
	}
	proxy := envOf(buildHermesProxy(&h, r, hermesProxyEnv(&h, r, "{}", "", nil), "x").Spec.Template.Spec.Containers[0])
	if ref := proxy["TELEGRAM_BOT_TOKEN"].ValueFrom; ref == nil || ref.SecretKeyRef.Name != "tg" || ref.SecretKeyRef.Key != "token" {
		t.Fatalf("proxy token %+v", proxy["TELEGRAM_BOT_TOKEN"])
	}
	if refs := hermesProxySecretRefs(&h, r); !slices.Contains(refs["tg"], "token") {
		t.Fatalf("rotation of the token must restart the proxy: %v", refs)
	}

	reader := fake.NewClientBuilder().WithObjects(
		&corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: host.KeySecretName("u1"), Namespace: "ns"},
			Data: map[string][]byte{host.KeySecretDataKey: []byte("bearer")}},
		&corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "extra", Namespace: "ns"}, Data: map[string][]byte{"HERMES_X": []byte("1")}},
	).Build()
	rec := &HermesAgentReconciler{APIReader: reader}
	env, err := rec.sandboxEnv(context.Background(), &h)
	if err != nil {
		t.Fatal(err)
	}
	want := map[string]string{"TELEGRAM_BOT_TOKEN": "bearer", "TELEGRAM_ALLOWED_USERS": "1,2", "TELEGRAM_HOME_CHANNEL": "1",
		"HERMES_TELEGRAM_DISABLE_FALLBACK_IPS": "1", "HERMES_X": "1"}
	for k, v := range want {
		if env[k] != v {
			t.Fatalf("sandbox env %s = %q, want %q", k, env[k], v)
		}
	}
}

func TestSecretRefCannotSetAChannelsEnv(t *testing.T) {
	_, h := telegramFixture()
	h.Spec.SecretRef = &v1.LocalObjectRef{Name: "extra"}
	reader := fake.NewClientBuilder().WithObjects(
		&corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: "extra", Namespace: "ns"},
			Data: map[string][]byte{"TELEGRAM_BOT_TOKEN": []byte("123:real")}},
	).Build()
	_, err := (&HermesAgentReconciler{APIReader: reader}).sandboxEnv(context.Background(), &h)
	if !errors.Is(err, errChannelEnv) || strings.Contains(err.Error(), "123:real") {
		t.Fatalf("err %v", err)
	}
}

func TestHermesChannelsCEL(t *testing.T) {
	tg := func(name string) v1.HermesChannelSpec {
		return v1.HermesChannelSpec{Name: name, Type: "telegram", Telegram: &v1.HermesTelegramSpec{
			BotToken: v1.ChannelTokenSpec{SecretRef: v1.SecretKeyRef{Name: "tg", Key: "token"}}}}
	}
	for name, tc := range map[string]struct {
		channels []v1.HermesChannelSpec
		ok       bool
	}{
		"one telegram":            {[]v1.HermesChannelSpec{tg("a")}, true},
		"two telegram":            {[]v1.HermesChannelSpec{tg("a"), tg("b")}, false},
		"telegram without block":  {[]v1.HermesChannelSpec{{Name: "a", Type: "telegram"}}, false},
		"a2a with telegram block": {[]v1.HermesChannelSpec{{Name: "a", Type: "a2a", Telegram: tg("x").Telegram}}, false},
		"a2a and telegram": {[]v1.HermesChannelSpec{tg("t"), {Name: "a", Type: "a2a", A2A: &v1.A2ASpec{Auth: v1.A2AAuthSpec{
			SecretRef: v1.SecretKeyRef{Name: "c", Key: "k"}}}}}, true},
	} {
		t.Run(name, func(t *testing.T) {
			_, h := hermesFixture()
			h.ObjectMeta = metav1.ObjectMeta{Name: "h-cel", Namespace: WatchNamespace}
			h.Spec.ProfileRef = v1.LocalObjectRef{Name: "none"}
			h.Spec.Channels = tc.channels
			err := k8sClient.Create(context.Background(), &h)
			if err == nil {
				_ = k8sClient.Delete(context.Background(), &h)
			}
			if (err == nil) != tc.ok {
				t.Fatalf("accepted=%v want %v: %v", err == nil, tc.ok, err)
			}
		})
	}
}

func TestProxyRolledOut(t *testing.T) {
	sts := func(gen, observed int64, cur, upd string, ready int32) *appsv1.StatefulSet {
		return &appsv1.StatefulSet{ObjectMeta: metav1.ObjectMeta{Generation: gen}, Status: appsv1.StatefulSetStatus{
			ObservedGeneration: observed, CurrentRevision: cur, UpdateRevision: upd, ReadyReplicas: ready}}
	}
	for name, tc := range map[string]struct {
		s    *appsv1.StatefulSet
		want bool
	}{
		"rolled out":           {sts(2, 2, "r2", "r2", 1), true},
		"spec not yet seen":    {sts(3, 2, "r2", "r2", 1), false},
		"old pod still serves": {sts(2, 2, "r1", "r2", 1), false},
		"not ready":            {sts(2, 2, "r2", "r2", 0), false},
	} {
		if got := proxyRolledOut(tc.s); got != tc.want {
			t.Errorf("%s: got %v", name, got)
		}
	}
}

func a2aFixture() (v1.HermesProfile, v1.HermesAgent) {
	p, h := hermesFixture()
	h.Spec.Channels = []v1.HermesChannelSpec{{Name: "a2a", Type: "a2a", A2A: &v1.A2ASpec{Auth: v1.A2AAuthSpec{
		Header: "x-a2a-custom-api-key", SecretRef: v1.SecretKeyRef{Name: "callers", Key: "token"}}}}}
	return p, h
}

func TestA2AChannelWiresProxyAndSandbox(t *testing.T) {
	p, h := a2aFixture()
	r, err := resolveHermes(p, h)
	if err != nil {
		t.Fatal(err)
	}
	proxy := envOf(buildHermesProxy(&h, r, hermesProxyEnv(&h, r, "{}", "https://ach-agent--h.ns.svc.cluster.local:8080", []byte("CA")), "x").Spec.Template.Spec.Containers[0])
	var a2a map[string]string
	if err := json.Unmarshal([]byte(proxy["HERMES_A2A"].Value), &a2a); err != nil ||
		a2a["channel"] != "a2a" || a2a["header"] != "x-a2a-custom-api-key" || a2a["url"] != "https://ach-agent--h.ns.svc.cluster.local:8080" {
		t.Fatalf("HERMES_A2A %v %v", a2a, err)
	}
	if ref := proxy["HERMES_A2A_TOKEN"].ValueFrom; ref == nil || ref.SecretKeyRef.Name != "callers" {
		t.Fatalf("caller key %+v", proxy["HERMES_A2A_TOKEN"])
	}
	if proxy["ACH_AGENT_EXECUTION_CA_PEM"].Value != "CA" {
		t.Fatal("the proxy must trust the gateway CA")
	}
	if refs := hermesProxySecretRefs(&h, r); !slices.Contains(refs["callers"], "token") {
		t.Fatalf("a rotated caller key must restart the proxy: %v", refs)
	}

	reader := fake.NewClientBuilder().WithObjects(&corev1.Secret{ObjectMeta: metav1.ObjectMeta{Name: host.KeySecretName("u1"), Namespace: "ns"},
		Data: map[string][]byte{host.KeySecretDataKey: []byte("bearer")}}).Build()
	env, err := (&HermesAgentReconciler{APIReader: reader}).sandboxEnv(context.Background(), &h)
	if err != nil {
		t.Fatal(err)
	}
	want := map[string]string{"A2A_PEER_TOKENS": "ach-proxy:bearer", "A2A_TRUSTED_PEERS": "ach-proxy", "A2A_HOST": "0.0.0.0", "A2A_PORT": "9900", "A2A_AGENT_NAME": "h",
		"A2A_PUBLIC_URL": "http://hermes-h.ns.svc.cluster.local:8081/channels/a2a/"}
	for k, v := range want {
		if env[k] != v {
			t.Fatalf("sandbox env %s = %q, want %q", k, env[k], v)
		}
	}
	h.Spec.Expose = &v1.HermesExposeSpec{Route: &v1.RouteSpec{Hostname: "hermes.example.com", Path: "/team/"}}
	if got := hermesA2APublicURL(&h, "a2a"); got != "https://hermes.example.com/team/channels/a2a/" {
		t.Fatalf("public url %s", got)
	}
}

func TestHermesRoutePublishesOnlyChannels(t *testing.T) {
	route := &v1.RouteSpec{Hostname: "hermes.example.com", Path: "/team"}
	got := httpRoute(route, v1.ParentRef{Name: "gw"}, "/channels/", metav1.ObjectMeta{Name: "hermes-h"}, "hermes-h", hermesProxyPort)
	rule := got.Spec.Rules[0]
	if *rule.Matches[0].Path.Value != "/team/channels/" || *rule.Filters[0].URLRewrite.Path.ReplacePrefixMatch != "/channels/" {
		t.Fatalf("match %s rewrite %+v", *rule.Matches[0].Path.Value, rule.Filters)
	}
	root := httpRoute(&v1.RouteSpec{Hostname: "h"}, v1.ParentRef{Name: "gw"}, "/channels/", metav1.ObjectMeta{}, "hermes-h", hermesProxyPort)
	if *root.Spec.Rules[0].Matches[0].Path.Value != "/channels/" || root.Spec.Rules[0].Filters != nil {
		t.Fatalf("root route %+v", root.Spec.Rules[0])
	}
}

func TestHermesExposeRouteNeedsA2AChannel(t *testing.T) {
	_, h := hermesFixture()
	h.ObjectMeta = metav1.ObjectMeta{Name: "h-route-cel", Namespace: WatchNamespace}
	h.Spec.ProfileRef = v1.LocalObjectRef{Name: "none"}
	h.Spec.Expose = &v1.HermesExposeSpec{Route: &v1.RouteSpec{Hostname: "hermes.example.com"}}
	if err := k8sClient.Create(context.Background(), &h); err == nil {
		_ = k8sClient.Delete(context.Background(), &h)
		t.Fatal("expose.route without an a2a channel must be refused")
	}
	h.Spec.Channels = []v1.HermesChannelSpec{{Name: "a2a", Type: "a2a", A2A: &v1.A2ASpec{Auth: v1.A2AAuthSpec{
		SecretRef: v1.SecretKeyRef{Name: "c", Key: "k"}}}}}
	if err := k8sClient.Create(context.Background(), &h); err != nil {
		t.Fatalf("expose.route with an a2a channel: %v", err)
	}
	_ = k8sClient.Delete(context.Background(), &h)
}

func TestPruneOwnedLeavesForeignObjects(t *testing.T) {
	_, h := hermesFixture()
	scheme := runtime.NewScheme()
	_ = corev1.AddToScheme(scheme)
	_ = v1.AddToScheme(scheme)
	owned := &corev1.Service{ObjectMeta: metav1.ObjectMeta{Name: "owned", Namespace: "ns"}}
	_ = controllerutil.SetControllerReference(&h, owned, scheme)
	foreign := &corev1.Service{ObjectMeta: metav1.ObjectMeta{Name: "foreign", Namespace: "ns"}}
	c := fake.NewClientBuilder().WithScheme(scheme).WithObjects(owned, foreign).Build()
	for _, name := range []string{"owned", "foreign", "missing"} {
		if err := pruneOwned(context.Background(), c, &h, &corev1.Service{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: "ns"}}); err != nil {
			t.Fatal(err)
		}
	}
	var svcs corev1.ServiceList
	_ = c.List(context.Background(), &svcs)
	if len(svcs.Items) != 1 || svcs.Items[0].Name != "foreign" {
		t.Fatalf("left %v", svcs.Items)
	}
}
