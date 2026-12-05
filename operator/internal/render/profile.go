// SPDX-License-Identifier: Apache-2.0

package render

import (
	"cmp"

	v1 "github.com/ackstorm/ach-agent/operator/api/v1alpha1"
)

// ResolveProfile lays the Agent's runtime fields over its profile's, once: the returned Agent
// carries the merged engine, limits, workspace, artifacts and timezone; the returned profile carries the
// merged sandbox image, resources, ready timeout and forwardEnv (an Agent's list replaces the
// profile's whole). The sandbox policy is left to BuildPolicy, which merges the two policies by
// its own rules.
func ResolveProfile(p v1.AgentProfile, a v1.Agent) (v1.AgentProfile, v1.Agent) {
	p, a = *p.DeepCopy(), *a.DeepCopy()
	a.Spec.AgentDefaults = mergeDefaults(a.Spec.AgentDefaults, p.Spec.AgentDefaults)
	if s := a.Spec.Sandbox; s != nil {
		p.Spec.Sandbox.OpenShell = ResolveOpenShell(p.Spec.Sandbox.OpenShell, s.OpenShell)
		if s.ForwardEnv != nil {
			p.Spec.Sandbox.ForwardEnv = s.ForwardEnv
		}
	}
	return p, a
}

func mergeDefaults(over, base v1.AgentDefaults) v1.AgentDefaults {
	return v1.AgentDefaults{
		Engine:    ResolveEngine(over.Engine, base.Engine),
		Limits:    ResolveLimits(over.Limits, base.Limits),
		Workspace: ResolveWorkspace(over.Workspace, base.Workspace),
		Artifacts: ResolveArtifacts(over.Artifacts, base.Artifacts),
		Timezone:  cmp.Or(over.Timezone, base.Timezone),
	}
}

// ResolveOpenShell lays an agent's sandbox fields over the profile's, per field. Policy is not
// merged here.
func ResolveOpenShell(profile v1.OpenShellSpec, agent *v1.AgentOpenShellSpec) v1.OpenShellSpec {
	out := *profile.DeepCopy()
	if agent == nil {
		return out
	}
	if agent.Image != "" {
		out.Image = agent.Image
	}
	if agent.ReadyTimeoutSeconds != nil {
		out.ReadyTimeoutSeconds = agent.ReadyTimeoutSeconds
	}
	if r := agent.Resources; r != nil {
		if out.Resources == nil {
			out.Resources = &v1.SandboxResources{}
		}
		for _, f := range []struct {
			dst *string
			src string
		}{
			{&out.Resources.CPU, r.CPU}, {&out.Resources.Memory, r.Memory}, {&out.Resources.EphemeralStorage, r.EphemeralStorage},
		} {
			if f.src != "" {
				*f.dst = f.src
			}
		}
	}
	return out
}
