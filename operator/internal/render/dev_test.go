// SPDX-License-Identifier: Apache-2.0

package render

import (
	"slices"
	"strings"
	"testing"

	v1 "github.com/ackstorm/ach-agent/operator/api/v1alpha1"
)

func devAchAgent() v1.Agent {
	_, a := minimalFixture()
	a.Spec.CapabilityServer, a.Spec.Standalone = "ach", nil
	a.Spec.Ach = &v1.AchServerSpec{BaseURL: "https://ach.example.com", Environment: "prod",
		KeyFrom: v1.AchKeyFrom{SecretKeyRef: &v1.SecretKeyRef{Name: "ach-key", Key: "ek"}},
		Model:   v1.AchModelSpec{Name: "cluster-model"},
		McpServers: []v1.StandaloneMcpServerSpec{{Name: "gitlab", URL: "https://gitlab.example.com/mcp",
			Headers: map[string]v1.HeaderValue{"Authorization": {SecretKeyRef: &v1.SecretKeyRef{Name: "gitlab-rw", Key: "token"}}}}}}
	return a
}

func TestLocalProfileIsComplete(t *testing.T) {
	ach := devAchAgent()
	_, sa := minimalFixture()
	for name, a := range map[string]v1.Agent{"ach": ach, "standalone": sa} {
		if _, _, err := Render(ResolveProfile(LocalProfile(), a)); err != nil {
			t.Errorf("%s: %v", name, err)
		}
	}
}

func TestRenderDev(t *testing.T) {
	a := devAchAgent()
	a.Spec.Workspace = &v1.WorkspaceSpec{Persistence: &v1.WorkspacePersistenceSpec{Type: "s3"}}
	a.Spec.Artifacts = &v1.ArtifactsSpec{Enabled: ptr(true)}
	a.Spec.Memory = &v1.MemorySpec{Type: "ach-memory", AchMemory: &v1.AchMemorySpec{Endpoint: "https://memory.example.com/mcp/"}}
	a.Spec.Channels = append(a.Spec.Channels, v1.ChannelSpec{Name: "hook", Type: "webhook", Source: "generic", Webhook: &v1.WebhookSpec{Auth: v1.WebhookAuthSpec{Type: "header_token", Header: "X-Token", SecretRef: &v1.SecretKeyRef{Name: "hook-auth", Key: "secret"}}}},
		v1.ChannelSpec{Name: "c2", Type: "cron", Cron: &v1.CronSpec{Schedule: "0 * * * *"},
			Delivery: &v1.DeliverySpec{URL: "https://example.com/d", Headers: map[string]v1.HeaderValue{"X-Key": {SecretKeyRef: &v1.SecretKeyRef{Name: "dl-key", Key: "k"}}}}})
	a.Spec.Dev = &v1.DevSpec{
		Ach:    &v1.DevAchSpec{Profile: "default", Environments: []string{"dev-env", "tools-a", "tools-b"}, Model: &v1.AchModelSpec{Name: "dev-model"}},
		Prompt: &v1.DevPromptSpec{System: v1.DevSystemPrompt{Type: "file", File: "./AGENTS.md"}},
		Skills: []v1.DevSkill{{Name: "triage", Path: "./skills/triage"}},
	}
	r, err := RenderDev(a)
	if err != nil {
		t.Fatal(err)
	}
	c := r.Config
	if c.Capability.Ach == nil || c.Capability.Ach.Environment != "dev-env" || c.Capability.Ach.Model.Name != "dev-model" {
		t.Errorf("capability: %+v", c.Capability.Ach)
	}
	if !slices.Equal(r.Environments, []string{"tools-a", "tools-b"}) {
		t.Errorf("environments %v", r.Environments)
	}
	if c.Workspace.Persistence.Type != "none" {
		t.Errorf("persistence %q", c.Workspace.Persistence.Type)
	}
	if c.Artifacts.Enabled {
		t.Error("artifacts on")
	}
	if len(c.Channels) != len(a.Spec.Channels) {
		t.Errorf("channels %v", c.Channels)
	}
	hook := channelSecretEnvName(&a.Spec.Channels[len(a.Spec.Channels)-2])
	if r.Secrets[hook] != DevEnvName("hook-auth", "secret") || !slices.Contains(r.Optional, hook) {
		t.Errorf("webhook alias %q: secrets %v optional %v", hook, r.Secrets, r.Optional)
	}
	if h0 := DeliveryEnvPrefix("c2") + "_H0"; !slices.Contains(r.Optional, h0) || r.Secrets[h0] != DevEnvName("dl-key", "k") {
		t.Errorf("delivery alias %q: secrets %v optional %v", h0, r.Secrets, r.Optional)
	}
	if c.Memory == nil {
		t.Error("memory dropped")
	}
	want := DevEnvName("gitlab-rw", "token")
	if want != "GITLAB_RW_TOKEN" {
		t.Fatalf("DevEnvName %q", want)
	}
	var found bool
	for alias, v := range r.Secrets {
		if strings.Contains(alias, "GITLAB") && v == want {
			found = true
		}
		if alias == AchKeyEnv {
			t.Error("ACH key listed")
		}
	}
	if !found {
		t.Errorf("secrets %v", r.Secrets)
	}
	if r.PromptFile != "./AGENTS.md" || len(r.Skills) != 1 || r.Skills[0].Name != "triage" {
		t.Errorf("prompt/skills: %q %v", r.PromptFile, r.Skills)
	}
}

func TestRenderDevRefusesPi(t *testing.T) {
	a := devAchAgent()
	a.Spec.Engine = &v1.EngineSpec{Type: ptr("pi")}
	if _, err := RenderDev(a); err == nil || !strings.Contains(err.Error(), "pi is not supported") {
		t.Fatalf("err %v", err)
	}
}

func TestRenderDevWrongBlock(t *testing.T) {
	_, sa := minimalFixture()
	sa.Spec.Dev = &v1.DevSpec{Ach: &v1.DevAchSpec{Environments: []string{"x"}}}
	if _, err := RenderDev(sa); err == nil {
		t.Error("dev.ach on standalone accepted")
	}
	a := devAchAgent()
	a.Spec.Dev = &v1.DevSpec{Standalone: &v1.DevStandaloneSpec{}}
	if _, err := RenderDev(a); err == nil {
		t.Error("dev.standalone on ach accepted")
	}
}
