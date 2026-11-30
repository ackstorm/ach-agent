// SPDX-License-Identifier: Apache-2.0

package controller

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"slices"
	"strings"
	"time"

	appsv1 "k8s.io/api/apps/v1"
	corev1 "k8s.io/api/core/v1"
	apiextensionsv1 "k8s.io/apiextensions-apiserver/pkg/apis/apiextensions/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	"k8s.io/apimachinery/pkg/api/meta"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/apimachinery/pkg/util/intstr"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	"sigs.k8s.io/controller-runtime/pkg/handler"
	"sigs.k8s.io/controller-runtime/pkg/reconcile"
	gatewayv1 "sigs.k8s.io/gateway-api/apis/v1"

	achv1alpha1 "github.com/ackstorm/ach-agent/operator/api/v1alpha1"
	"github.com/ackstorm/ach-agent/operator/internal/openshell"
	"github.com/ackstorm/ach-agent/operator/internal/render"
)

// +kubebuilder:rbac:groups=ach-agent.ackstorm.ai,resources=hermesagents,verbs=get;list;watch;update;patch
// +kubebuilder:rbac:groups=ach-agent.ackstorm.ai,resources=hermesagents/finalizers,verbs=update
// +kubebuilder:rbac:groups=ach-agent.ackstorm.ai,resources=hermesagents/status,verbs=get;update;patch
// +kubebuilder:rbac:groups=ach-agent.ackstorm.ai,resources=hermesprofiles,verbs=get;list;watch

const (
	hermesOwnerKind    = "HermesAgent"
	hermesLabelKey     = "ach-agent.ackstorm.ai/hermes-agent"
	componentProxy     = "credential-proxy"
	hermesProxyPort    = int32(controlServicePort)
	hermesProxyBearer  = "ACH_PROXY_TOKEN"
	hermesUserHome     = "/sandbox/ach/home"
	condHermesReady    = "Ready"
	hermesRequeueAfter = 30 * time.Second

	hermesConfigHashAnnotation = "ach-agent.ackstorm.ai/config-hash"
)

// hermesResolved is a HermesAgent laid over its HermesProfile: what the proxy and the sandbox
// are built from.
type hermesResolved struct {
	Proxy       achv1alpha1.HermesProxySpec
	OpenShell   achv1alpha1.OpenShellSpec
	AgentPolicy *apiextensionsv1.JSON
	Persistence *achv1alpha1.HermesPersistenceSpec
	Capability  render.WSCapabilityBlock
	Bindings    []render.EnvBinding
}

func resolveHermes(p achv1alpha1.HermesProfile, h achv1alpha1.HermesAgent) (hermesResolved, error) {
	r := hermesResolved{Proxy: p.Spec.Proxy, Persistence: p.Spec.Persistence}
	var agentOS *achv1alpha1.AgentOpenShellSpec
	if s := h.Spec.Sandbox; s != nil && s.OpenShell != nil {
		agentOS, r.AgentPolicy = s.OpenShell, s.OpenShell.Policy
	}
	r.OpenShell = render.ResolveOpenShell(p.Spec.Sandbox.OpenShell, agentOS)
	if h.Spec.Persistence != nil {
		r.Persistence = h.Spec.Persistence
	}
	if r.Persistence == nil {
		return r, errors.New("persistence: set it on the HermesAgent or its HermesProfile")
	}
	capability, bindings, err := render.RenderCapability(h.Spec.CapabilityServer, h.Spec.Standalone, h.Spec.Ach, nil)
	if err != nil {
		return r, err
	}
	if name, api, params := hermesModel(capability); api != render.DefaultModelType || len(params) > 0 {
		return r, fmt.Errorf("model %s: Hermes needs api openai and no params", name)
	}
	r.Capability, r.Bindings = capability, bindings
	return r, nil
}

// hermesModel is the name, wire type and params of the capability's chat model.
func hermesModel(c render.WSCapabilityBlock) (name, api string, params map[string]any) {
	if c.Ach != nil {
		return c.Ach.Model.Name, c.Ach.Model.Type, c.Ach.Model.Params
	}
	return c.Standalone.Model.Name, c.Standalone.Model.Type, c.Standalone.Model.Params
}

// HermesAgentReconciler runs each HermesAgent as a credential-proxy StatefulSet plus one
// OpenShell sandbox. Gateway sandboxes raise no Kubernetes events, so it requeues on a timer.
type HermesAgentReconciler struct {
	Client           client.Client
	APIReader        client.Reader
	Scheme           *runtime.Scheme
	Sandboxes        *openshell.OpenShell
	SandboxNamespace string
	// RouteParent is the default parentRef of the proxy's HTTPRoute (expose.route).
	RouteParent achv1alpha1.ParentRef
	// HTTPRouteAvailable reports whether the cluster serves gateway.networking.k8s.io/v1.
	HTTPRouteAvailable bool
}

func hermesProxyName(h *achv1alpha1.HermesAgent) string { return "hermes-" + h.Name }

func hermesLabels(h *achv1alpha1.HermesAgent) map[string]string {
	return map[string]string{hermesLabelKey: h.Name, componentLabelKey: componentProxy}
}

func (r *HermesAgentReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	var h achv1alpha1.HermesAgent
	if err := r.Client.Get(ctx, req.NamespacedName, &h); err != nil {
		return ctrl.Result{}, client.IgnoreNotFound(err)
	}
	if !h.DeletionTimestamp.IsZero() {
		return r.finalize(ctx, &h)
	}
	if controllerutil.AddFinalizer(&h, openshell.SandboxFinalizer) {
		return ctrl.Result{Requeue: true}, r.Client.Update(ctx, &h)
	}

	var profile achv1alpha1.HermesProfile
	if err := r.Client.Get(ctx, types.NamespacedName{Namespace: h.Namespace, Name: h.Spec.ProfileRef.Name}, &profile); err != nil {
		if apierrors.IsNotFound(err) {
			return r.status(ctx, &h, "ProfileNotFound", fmt.Sprintf("HermesProfile %q not found", h.Spec.ProfileRef.Name))
		}
		return ctrl.Result{}, err
	}
	resolved, err := resolveHermes(profile, h)
	if err != nil {
		return r.status(ctx, &h, "InvalidSpec", err.Error())
	}
	if err := ensureKeySecret(ctx, r.Client, r.APIReader, r.Scheme, &h, hermesOwnerKind, hermesLabels(&h)); err != nil {
		return r.status(ctx, &h, "KeySecretFailed", err.Error())
	}
	userConfig, err := hermesUserConfig(&h)
	if err != nil {
		return r.status(ctx, &h, "InvalidConfig", err.Error())
	}
	env, err := r.sandboxEnv(ctx, &h)
	if errors.Is(err, errChannelEnv) {
		return r.status(ctx, &h, "InvalidSpec", err.Error())
	}
	if err != nil {
		return r.status(ctx, &h, "SecretsUnresolved", err.Error())
	}
	var a2aURL string
	var exposePort int32
	a2aService, url := r.Sandboxes.HermesEndpoint(client.ObjectKeyFromObject(&h), h.UID, hermesA2APort)
	if a2aChannel(&h) != nil {
		exposePort, a2aURL = hermesA2APort, url
	}
	if err := r.reconcileA2AService(ctx, &h, a2aService); err != nil {
		return ctrl.Result{}, err
	}
	proxyEnv := hermesProxyEnv(&h, resolved, userConfig, a2aURL, r.Sandboxes.Config.CA)
	secretHash, err := hashSecrets(ctx, r.APIReader, h.Namespace, h.UID, hermesProxySecretRefs(&h, resolved))
	if err != nil {
		return ctrl.Result{}, err
	}
	envJSON, err := json.Marshal(proxyEnv)
	if err != nil {
		return ctrl.Result{}, err
	}
	sts, err := r.applyProxy(ctx, &h, resolved, proxyEnv, computeConfigHash(nil, envJSON, resolved.Proxy.Image, secretHash))
	if err != nil {
		return ctrl.Result{}, err
	}
	// Hermes downloads its bundle from the proxy when its sandbox starts: a sandbox replaced before
	// the proxy rolls gets the old proxy's bundle.
	if !proxyRolledOut(sts) {
		return r.status(ctx, &h, "ProxyNotReady", "credential proxy is rolling out")
	}
	sum := sha256.New()
	// The bundle is fetched at sandbox start: a change to what the proxy renders it from, to the
	// sandbox or to the start command replaces the sandbox. A rotated proxy Secret does not.
	_ = json.NewEncoder(sum).Encode([]any{env, resolved.OpenShell, resolved.AgentPolicy, proxyEnv, openshell.HermesCommand})
	ready, phase, err := r.Sandboxes.EnsureHermes(ctx, r.APIReader, r.Client, openshell.HermesSandbox{
		Owner: client.ObjectKeyFromObject(&h), UID: h.UID, OpenShell: resolved.OpenShell, AgentPolicy: resolved.AgentPolicy,
		Volume: resolved.Persistence.Volume, Env: env,
		ProxyHost: hermesProxyHost(&h), ProxyPort: uint32(hermesProxyPort),
		ExposePort: exposePort,
		Hash:       hex.EncodeToString(sum.Sum(nil))[:16],
	})
	switch {
	case errors.Is(err, openshell.ErrPolicyRejected), errors.Is(err, openshell.ErrResourcesUnsupported):
		return r.status(ctx, &h, "SandboxRefused", err.Error())
	case err != nil:
		return ctrl.Result{}, err
	case !ready:
		return r.status(ctx, &h, "SandboxNotReady", phase)
	}
	// Last, as for an Agent: a route that cannot be published leaves Hermes running.
	reason, msg, err := r.reconcileHermesRoute(ctx, &h)
	if err != nil {
		return ctrl.Result{}, err
	}
	if reason != "" {
		return r.status(ctx, &h, reason, msg)
	}
	return r.status(ctx, &h, "Ready", "Hermes is running")
}

// proxyRolledOut reports whether the proxy StatefulSet runs its current template and is ready.
func proxyRolledOut(sts *appsv1.StatefulSet) bool {
	st := sts.Status
	return st.ObservedGeneration >= sts.Generation && st.UpdateRevision == st.CurrentRevision && st.ReadyReplicas >= 1
}

func hermesProxyHost(h *achv1alpha1.HermesAgent) string {
	return fmt.Sprintf("%s.%s.svc.cluster.local", hermesProxyName(h), h.Namespace)
}

// sandboxEnv is everything Hermes gets: its home, the proxy and its bearer, and every key of
// spec.secretRef. Secret values are part of the spec hash, so a rotated token replaces the sandbox.
func (r *HermesAgentReconciler) sandboxEnv(ctx context.Context, h *achv1alpha1.HermesAgent) (map[string]string, error) {
	env := map[string]string{}
	if ref := h.Spec.SecretRef; ref != nil {
		var s corev1.Secret
		if err := r.APIReader.Get(ctx, types.NamespacedName{Namespace: h.Namespace, Name: ref.Name}, &s); err != nil {
			return nil, fmt.Errorf("secretRef %s: %w", ref.Name, err)
		}
		for k := range s.Data {
			if owner := channelOwning(h, k); owner != "" {
				return nil, fmt.Errorf("secretRef %s key %s: %w %s", ref.Name, k, errChannelEnv, owner)
			}
		}
		for k, v := range s.Data {
			env[k] = string(v)
		}
	}
	var key corev1.Secret
	if err := r.APIReader.Get(ctx, types.NamespacedName{Namespace: h.Namespace, Name: workspaceKeySecretName(string(h.UID))}, &key); err != nil {
		return nil, err
	}
	maps.Copy(env, map[string]string{
		"HERMES_HOME":     openshell.HermesHome,
		"HOME":            hermesUserHome,
		"ACH_PROXY_URL":   fmt.Sprintf("http://%s:%d", hermesProxyHost(h), hermesProxyPort),
		hermesProxyBearer: string(key.Data[workspaceKeyDataKey]),
	})
	if tg := telegramChannel(h); tg != nil {
		// Hermes sends the proxy's bearer as its bot token; the proxy swaps in the real one.
		env["TELEGRAM_BOT_TOKEN"] = env[hermesProxyBearer]
		setNonEmpty(env, "TELEGRAM_ALLOWED_USERS", strings.Join(tg.AllowedUsers, ","))
		setNonEmpty(env, "TELEGRAM_HOME_CHANNEL", tg.HomeChannel)
		// The adapter otherwise spends its connect timeout discovering api.telegram.org IPs over DoH.
		env["HERMES_TELEGRAM_DISABLE_FALLBACK_IPS"] = "1"
	}
	if c := a2aChannel(h); c != nil {
		// Hermes' A2A server accepts one named peer, the proxy, by the bearer the sandbox already
		// holds; callers authenticate at the proxy. A shared A2A_BEARER_TOKEN would name the peer
		// by its IP (the supervisor's loopback), which Hermes refuses on a network bind.
		maps.Copy(env, map[string]string{
			"A2A_PEER_TOKENS":   hermesA2APeer + ":" + env[hermesProxyBearer],
			"A2A_TRUSTED_PEERS": hermesA2APeer,
			"A2A_HOST":          "0.0.0.0",
			"A2A_PORT":          fmt.Sprint(hermesA2APort),
			"A2A_PUBLIC_URL":    hermesA2APublicURL(h, c.Name),
			"A2A_AGENT_NAME":    h.Name,
		})
	}
	return env, nil
}

// errChannelEnv refuses a secretRef key that a configured channel sets: the channel owns it.
var errChannelEnv = errors.New("is set by spec.channels")

// channelEnvPrefix is the sandbox env each channel type owns.
var channelEnvPrefix = map[string]string{"telegram": "TELEGRAM_", "a2a": "A2A_"}

// channelOwning names the configured channel that owns env var k, "" when none does.
func channelOwning(h *achv1alpha1.HermesAgent, k string) string {
	for _, c := range h.Spec.Channels {
		if p := channelEnvPrefix[c.Type]; p != "" && strings.HasPrefix(k, p) {
			return c.Name
		}
	}
	return ""
}

func telegramChannel(h *achv1alpha1.HermesAgent) *achv1alpha1.HermesTelegramSpec {
	for _, c := range h.Spec.Channels {
		if c.Telegram != nil {
			return c.Telegram
		}
	}
	return nil
}

func setNonEmpty(env map[string]string, k, v string) {
	if v != "" {
		env[k] = v
	}
}

// hermesUserConfig is spec.config as compact JSON for the proxy, "{}" when unset.
func hermesUserConfig(h *achv1alpha1.HermesAgent) (string, error) {
	if h.Spec.Config == nil || len(h.Spec.Config.Raw) == 0 {
		return "{}", nil
	}
	var cfg bytes.Buffer
	if err := json.Compact(&cfg, h.Spec.Config.Raw); err != nil {
		return "", fmt.Errorf("spec.config: %w", err)
	}
	return cfg.String(), nil
}

func (r *HermesAgentReconciler) applyProxy(ctx context.Context, h *achv1alpha1.HermesAgent, res hermesResolved, env []corev1.EnvVar, configHash string) (*appsv1.StatefulSet, error) {
	svc := &corev1.Service{
		ObjectMeta: metav1.ObjectMeta{Name: hermesProxyName(h), Namespace: h.Namespace, Labels: hermesLabels(h)},
		Spec: corev1.ServiceSpec{Selector: hermesLabels(h), Ports: []corev1.ServicePort{{
			Name: "http", Port: hermesProxyPort, TargetPort: intstr.FromInt32(hermesProxyPort),
		}}},
	}
	sts := buildHermesProxy(h, res, env, configHash)
	for _, desired := range []client.Object{svc, sts} {
		existing := desired.DeepCopyObject().(client.Object)
		if _, err := controllerutil.CreateOrUpdate(ctx, r.Client, existing, func() error {
			copySpec(existing, desired)
			return controllerutil.SetControllerReference(h, existing, r.Scheme)
		}); err != nil {
			return nil, fmt.Errorf("apply %T %s: %w", desired, desired.GetName(), err)
		}
		if desired == sts {
			sts = existing.(*appsv1.StatefulSet)
		}
	}
	return sts, nil
}

// hermesProxyEnv is the proxy container env: the capability block, Hermes' config and voice
// models, the proxy bearer, the channel tokens and one variable per capability env binding.
func hermesProxyEnv(h *achv1alpha1.HermesAgent, res hermesResolved, userConfig, a2aURL string, ca []byte) []corev1.EnvVar {
	compact := func(v any) string {
		b, _ := json.Marshal(v) // plain structs and decoded JSON: Marshal cannot fail
		return string(b)
	}
	env := []corev1.EnvVar{
		{Name: "ACH_AGENT_NAME", Value: h.Name},
		{Name: "HERMES_CAPABILITY", Value: compact(res.Capability)},
		{Name: "HERMES_CONFIG", Value: userConfig},
	}
	if h.Spec.TTS != nil {
		env = append(env, corev1.EnvVar{Name: "HERMES_TTS", Value: compact(h.Spec.TTS)})
	}
	if h.Spec.STT != nil {
		env = append(env, corev1.EnvVar{Name: "HERMES_STT", Value: compact(h.Spec.STT)})
	}
	env = append(env, secretEnvVar(hermesProxyBearer, workspaceKeySecretName(string(h.UID)), workspaceKeyDataKey))
	if tg := telegramChannel(h); tg != nil {
		env = append(env, secretEnvVar("TELEGRAM_BOT_TOKEN", tg.BotToken.SecretRef.Name, tg.BotToken.SecretRef.Key))
	}
	if c := a2aChannel(h); c != nil {
		auth := c.A2A.Auth
		env = append(env, corev1.EnvVar{Name: "HERMES_A2A", Value: compact(map[string]string{
			"channel": c.Name, "url": a2aURL, "header": auth.Header})},
			secretEnvVar("HERMES_A2A_TOKEN", auth.SecretRef.Name, auth.SecretRef.Key))
		env = withExecutionCA(env, ca)
	}
	for _, b := range res.Bindings {
		switch {
		case b.SecretKeyRef != nil:
			env = append(env, secretEnvVar(b.Name, b.SecretKeyRef.Name, b.SecretKeyRef.Key))
		case b.Value != nil:
			env = append(env, corev1.EnvVar{Name: b.Name, Value: *b.Value})
		}
	}
	return env
}

// hermesProxySecretRefs is every Secret key the proxy env references: the per-agent key behind
// ACH_PROXY_TOKEN (recreated with a new value when deleted), the channel tokens and each
// capability binding.
func hermesProxySecretRefs(h *achv1alpha1.HermesAgent, res hermesResolved) map[string][]string {
	key := workspaceKeySecretName(string(h.UID))
	refs := map[string][]string{key: {workspaceKeyDataKey}}
	if tg := telegramChannel(h); tg != nil {
		refs[tg.BotToken.SecretRef.Name] = append(refs[tg.BotToken.SecretRef.Name], tg.BotToken.SecretRef.Key)
	}
	if c := a2aChannel(h); c != nil {
		ref := c.A2A.Auth.SecretRef
		refs[ref.Name] = append(refs[ref.Name], ref.Key)
	}
	for _, b := range res.Bindings {
		if b.SecretKeyRef != nil {
			refs[b.SecretKeyRef.Name] = append(refs[b.SecretKeyRef.Name], b.SecretKeyRef.Key)
		}
	}
	return refs
}

func secretEnvVar(name, secret, key string) corev1.EnvVar {
	return corev1.EnvVar{Name: name, ValueFrom: &corev1.EnvVarSource{SecretKeyRef: &corev1.SecretKeySelector{
		LocalObjectReference: corev1.LocalObjectReference{Name: secret}, Key: key}}}
}

// buildHermesProxy is the proxy StatefulSet. The config-hash pod annotation covers what the pod
// template does not show: the contents of the Secrets its env references.
func buildHermesProxy(h *achv1alpha1.HermesAgent, res hermesResolved, env []corev1.EnvVar, configHash string) *appsv1.StatefulSet {
	one, uid := int32(1), agentUID
	falseVal, trueVal := false, true
	volumes := []corev1.Volume{{Name: tmpVolumeName, VolumeSource: corev1.VolumeSource{EmptyDir: &corev1.EmptyDirVolumeSource{}}}}
	mounts := []corev1.VolumeMount{{Name: tmpVolumeName, MountPath: tmpMountDir}}
	if ach := h.Spec.Ach; ach != nil && ach.KeyFrom.TokenExchange != nil {
		exp := achTokenExpirationSeconds
		volumes = append(volumes, corev1.Volume{Name: achTokenVolumeName, VolumeSource: corev1.VolumeSource{
			Projected: &corev1.ProjectedVolumeSource{Sources: []corev1.VolumeProjection{{
				ServiceAccountToken: &corev1.ServiceAccountTokenProjection{
					Audience: render.ExchangeAudience(ach.BaseURL), ExpirationSeconds: &exp, Path: render.AchTokenFile,
				},
			}}},
		}})
		mounts = append(mounts, corev1.VolumeMount{Name: achTokenVolumeName, MountPath: render.AchTokenDir, ReadOnly: true})
	}
	resources := corev1.ResourceRequirements{
		Requests: corev1.ResourceList{corev1.ResourceCPU: defaultCPURequest.DeepCopy(), corev1.ResourceMemory: defaultMemoryRequest.DeepCopy()},
		Limits:   corev1.ResourceList{corev1.ResourceCPU: defaultCPULimit.DeepCopy(), corev1.ResourceMemory: defaultMemoryLimit.DeepCopy()},
	}
	if res.Proxy.Resources != nil {
		resources = *res.Proxy.Resources.DeepCopy()
	}
	probe := &corev1.Probe{ProbeHandler: corev1.ProbeHandler{HTTPGet: &corev1.HTTPGetAction{
		Path: "/healthz", Port: intstr.FromInt32(hermesProxyPort)}}, PeriodSeconds: 5}
	podLabels := hermesLabels(h)
	podLabels[ambientLabel] = "ambient"
	return &appsv1.StatefulSet{
		ObjectMeta: metav1.ObjectMeta{Name: hermesProxyName(h), Namespace: h.Namespace, Labels: hermesLabels(h)},
		Spec: appsv1.StatefulSetSpec{
			Replicas:    &one,
			ServiceName: hermesProxyName(h),
			Selector:    &metav1.LabelSelector{MatchLabels: hermesLabels(h)},
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{Labels: podLabels, Annotations: map[string]string{hermesConfigHashAnnotation: configHash}},
				Spec: corev1.PodSpec{
					ServiceAccountName:           res.Proxy.ServiceAccountName,
					NodeSelector:                 res.Proxy.NodeSelector,
					Tolerations:                  res.Proxy.Tolerations,
					ImagePullSecrets:             res.Proxy.ImagePullSecrets,
					AutomountServiceAccountToken: &falseVal,
					EnableServiceLinks:           &falseVal,
					SecurityContext: &corev1.PodSecurityContext{
						RunAsNonRoot: &trueVal, RunAsUser: &uid, RunAsGroup: &uid,
						SeccompProfile: &corev1.SeccompProfile{Type: corev1.SeccompProfileTypeRuntimeDefault},
					},
					Volumes: volumes,
					Containers: []corev1.Container{{
						Name:    componentProxy,
						Image:   res.Proxy.Image,
						Command: []string{"python", "-m", "ach_runtime", "credential-proxy", "--port", fmt.Sprint(hermesProxyPort)},
						Ports:   []corev1.ContainerPort{{Name: "http", ContainerPort: hermesProxyPort, Protocol: corev1.ProtocolTCP}},
						Env:     env, VolumeMounts: mounts,
						ReadinessProbe: probe, LivenessProbe: probe,
						Resources: resources,
						SecurityContext: &corev1.SecurityContext{
							ReadOnlyRootFilesystem: &trueVal, AllowPrivilegeEscalation: &falseVal,
							Capabilities: &corev1.Capabilities{Drop: []corev1.Capability{"ALL"}},
						},
					}},
				},
			},
		},
	}
}

// finalize removes the sandbox through the gateway and the PVC (neither has an owner
// reference), then the finalizer; the proxy objects go by owner reference.
func (r *HermesAgentReconciler) finalize(ctx context.Context, h *achv1alpha1.HermesAgent) (ctrl.Result, error) {
	if !controllerutil.ContainsFinalizer(h, openshell.SandboxFinalizer) {
		return ctrl.Result{}, nil
	}
	sandboxLeft, err := r.Sandboxes.RemoveAgentSandboxes(ctx, r.APIReader, string(h.UID))
	if err != nil {
		return ctrl.Result{}, err
	}
	volumeLeft, err := removeVolumes(ctx, r.APIReader, r.Client, r.SandboxNamespace, string(h.UID))
	if err != nil {
		return ctrl.Result{}, err
	}
	if sandboxLeft || volumeLeft {
		return ctrl.Result{RequeueAfter: 5 * time.Second}, nil
	}
	controllerutil.RemoveFinalizer(h, openshell.SandboxFinalizer)
	return ctrl.Result{}, r.Client.Update(ctx, h)
}

func (r *HermesAgentReconciler) status(ctx context.Context, h *achv1alpha1.HermesAgent, reason, msg string) (ctrl.Result, error) {
	cond := metav1.Condition{Type: condHermesReady, Status: metav1.ConditionFalse, Reason: reason, Message: msg, ObservedGeneration: h.Generation}
	if reason == "Ready" {
		cond.Status = metav1.ConditionTrue
	}
	before := slices.Clone(h.Status.Conditions)
	meta.SetStatusCondition(&h.Status.Conditions, cond)
	if h.Status.ObservedGeneration != h.Generation || !conditionsEqual(before, h.Status.Conditions) {
		h.Status.ObservedGeneration = h.Generation
		if err := r.Client.Status().Update(ctx, h); err != nil && !apierrors.IsConflict(err) {
			return ctrl.Result{}, err
		}
	}
	return ctrl.Result{RequeueAfter: hermesRequeueAfter}, nil
}

func conditionsEqual(a, b []metav1.Condition) bool {
	return slices.EqualFunc(a, b, func(x, y metav1.Condition) bool {
		return x.Type == y.Type && x.Status == y.Status && x.Reason == y.Reason && x.Message == y.Message && x.ObservedGeneration == y.ObservedGeneration
	})
}

func (r *HermesAgentReconciler) SetupWithManager(mgr ctrl.Manager) error {
	b := ctrl.NewControllerManagedBy(mgr).
		For(&achv1alpha1.HermesAgent{}).
		Owns(&appsv1.StatefulSet{}).
		Watches(&achv1alpha1.HermesProfile{}, handler.EnqueueRequestsFromMapFunc(r.hermesAgentsForProfile))
	if r.HTTPRouteAvailable {
		b = b.Owns(&gatewayv1.HTTPRoute{})
	}
	return b.Named("hermesagent").Complete(r)
}

func (r *HermesAgentReconciler) hermesAgentsForProfile(ctx context.Context, obj client.Object) []reconcile.Request {
	var list achv1alpha1.HermesAgentList
	if err := r.Client.List(ctx, &list, client.InNamespace(obj.GetNamespace())); err != nil {
		return nil
	}
	var reqs []reconcile.Request
	for i := range list.Items {
		if list.Items[i].Spec.ProfileRef.Name == obj.GetName() {
			reqs = append(reqs, reconcile.Request{NamespacedName: client.ObjectKeyFromObject(&list.Items[i])})
		}
	}
	return reqs
}
