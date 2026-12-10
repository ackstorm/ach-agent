// SPDX-License-Identifier: Apache-2.0

package render

import (
	"errors"
	"slices"
	"strings"

	kptr "k8s.io/utils/ptr"

	v1 "github.com/ackstorm/ach-agent/operator/api/v1alpha1"
)

// LocalProfile is the profile a dev run uses: run's local defaults.
func LocalProfile() v1.AgentProfile {
	return v1.AgentProfile{
		Spec: v1.AgentProfileSpec{
			Control: v1.ControlSpec{Image: "local"},
			Sandbox: v1.ProfileSandboxSpec{OpenShell: v1.OpenShellSpec{Image: "local"}},
			AgentDefaults: v1.AgentDefaults{
				Engine: &v1.EngineSpec{
					StartupTimeoutSeconds: kptr.To(int64(60)),
					Compaction:            &v1.CompactionSpec{Auto: kptr.To(true), Keep: &v1.CompactionKeepSpec{Tokens: kptr.To(int64(8000))}, Buffer: kptr.To(int64(20000))},
				},
				Limits: &v1.LimitsSpec{
					MaxActiveWorkspaces: kptr.To(int64(1)), MaxConcurrentInvocations: kptr.To(int64(1)), MaxInvocationSeconds: kptr.To(int64(600)),
					MaxQueuedTotal: kptr.To(int64(5)), IdempotencyWindowSeconds: kptr.To(int64(3600)), MaxSteps: kptr.To(int64(50)),
				},
				// ponytail: idle timeouts are a day so the workspace the TUI is attached to is never retired
				// under it; a dev session longer than that restarts `run`.
				Workspace: &v1.WorkspaceSpec{
					IdleTimeoutSeconds: kptr.To(int64(86400)), ShutdownTimeoutSeconds: kptr.To(int64(30)), MaxConcurrentSessions: kptr.To(int64(1)),
					Persistence: &v1.WorkspacePersistenceSpec{Type: "none"},
					Session:     &v1.WorkspaceSessionSpec{IdleTimeoutSeconds: kptr.To(int64(86400))},
				},
				Artifacts: &v1.ArtifactsSpec{Enabled: kptr.To(false), MaxArtifactBytes: kptr.To(int64(104857600)), RetentionDays: kptr.To(int64(0))},
			},
		},
	}
}

// DevEnvName is the shell variable of a Secret key: <SECRET>_<KEY>, upper case, anything
// outside A-Z0-9 turned into '_'. It is sanitizeEnvSegment(name + "_" + key).
func DevEnvName(secret, key string) string { return sanitizeEnvSegment(secret + "_" + key) }

// DevRender is the output of RenderDev; it marshals to line 4 of the contract.
type DevRender struct {
	Config   WSConfig          `json:"config"`
	Secrets  map[string]string `json:"secrets"`
	Optional []string          `json:"optional,omitempty"`
	// Environments are hydrated after the config's own, merged into one catalog.
	Environments []string      `json:"environments,omitempty"`
	PromptFile   string        `json:"promptFile,omitempty"`
	Skills       []v1.DevSkill `json:"skills,omitempty"`
}

// RenderDev checks the Agent as written, then renders it for a dev run. The caller has
// already run controller.Validate(LocalProfile(), a) (import cycle).
func RenderDev(a v1.Agent) (DevRender, error) {
	a = *a.DeepCopy()
	a.Namespace = "local"
	if a.UID == "" {
		a.UID = "00000000-0000-0000-0000-000000000000"
	}
	if e := a.Spec.Engine; e != nil && e.Type != nil && *e.Type == "pi" {
		return DevRender{}, errors.New("engine.type pi is not supported in a dev run")
	}
	dev := a.Spec.Dev
	if dev == nil {
		dev = &v1.DevSpec{}
	}
	if dev.Ach != nil {
		if a.Spec.Ach == nil {
			return DevRender{}, errors.New("dev.ach needs capabilityServer ach")
		}
		if len(dev.Ach.Environments) > 0 {
			a.Spec.Ach.Environment = dev.Ach.Environments[0]
		}
		if dev.Ach.Model != nil {
			a.Spec.Ach.Model = *dev.Ach.Model
		}
	}
	if dev.Standalone != nil {
		if a.Spec.Standalone == nil {
			return DevRender{}, errors.New("dev.standalone needs capabilityServer standalone")
		}
		if dev.Standalone.Model != nil {
			a.Spec.Standalone.Model = *dev.Standalone.Model
		}
	}

	local := LocalProfile()
	p, a := ResolveProfile(local, a)
	a.Spec.Workspace, a.Spec.Artifacts = local.Spec.Workspace, local.Spec.Artifacts
	a.Spec.Limits.MaxActiveWorkspaces = local.Spec.Limits.MaxActiveWorkspaces
	a.Spec.Limits.MaxConcurrentInvocations = local.Spec.Limits.MaxConcurrentInvocations

	cfg, bindings, err := Render(p, a)
	if err != nil {
		return DevRender{}, err
	}
	out := DevRender{Config: cfg, Secrets: map[string]string{}, Skills: dev.Skills}
	if dev.Ach != nil && len(dev.Ach.Environments) > 1 {
		out.Environments = dev.Ach.Environments[1:]
	}
	for _, b := range bindings {
		if b.Name != AchKeyEnv {
			out.Secrets[b.Name] = DevEnvName(b.SecretKeyRef.Name, b.SecretKeyRef.Key)
			if strings.HasPrefix(b.Name, "ACH_AGENT_DELIVERY_") {
				out.Optional = append(out.Optional, b.Name)
			}
		}
	}
	for _, e := range ChannelSecretEnv(p, a) {
		out.Secrets[e.EnvName] = DevEnvName(e.SecretName, e.Key)
		if !strings.HasPrefix(e.EnvName, "ACH_SECRET_CONTROL_ENV_") {
			out.Optional = append(out.Optional, e.EnvName)
		}
	}
	slices.Sort(out.Optional)
	if dev.Prompt != nil {
		out.PromptFile = dev.Prompt.System.File
	}
	return out, nil
}
