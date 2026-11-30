// SPDX-License-Identifier: Apache-2.0

package render

import (
	"testing"

	v1 "github.com/ackstorm/ach-agent/operator/api/v1alpha1"
)

func TestResolveProfileFlatWinsOverDefaultsAndAgentWinsOverFlat(t *testing.T) {
	p := v1.AgentProfile{Spec: v1.AgentProfileSpec{
		AgentDefaults: v1.AgentDefaults{Limits: &v1.LimitsSpec{MaxSteps: ptr(int64(20))}},
		Defaults: &v1.AgentDefaults{
			Limits: &v1.LimitsSpec{MaxSteps: ptr(int64(10)), MaxQueuedTotal: ptr(int64(5))},
			Engine: &v1.EngineSpec{Type: ptr("pi")},
		},
	}}
	a := v1.Agent{Spec: v1.AgentSpec{AgentDefaults: v1.AgentDefaults{Limits: &v1.LimitsSpec{MaxQueuedTotal: ptr(int64(7))}}}}
	_, got := ResolveProfile(p, a)
	if *got.Spec.Limits.MaxSteps != 20 || *got.Spec.Limits.MaxQueuedTotal != 7 || *got.Spec.Engine.Type != "pi" {
		t.Fatalf("limits %+v engine %+v", got.Spec.Limits, got.Spec.Engine)
	}
}

func TestResolveProfileSandboxOverride(t *testing.T) {
	p := v1.AgentProfile{Spec: v1.AgentProfileSpec{Sandbox: v1.ProfileSandboxSpec{OpenShell: v1.OpenShellSpec{
		Image: "exec:1", ReadyTimeoutSeconds: ptr(int64(90)),
		Resources: &v1.SandboxResources{Memory: "768Mi", EphemeralStorage: "2Gi"},
	}}}}
	a := v1.Agent{Spec: v1.AgentSpec{Sandbox: &v1.AgentSandboxSpec{OpenShell: &v1.AgentOpenShellSpec{
		Image: "exec-pi:1", Resources: &v1.SandboxResources{Memory: "2Gi"},
	}}}}
	gotP, _ := ResolveProfile(p, a)
	o := gotP.Spec.Sandbox.OpenShell
	if o.Image != "exec-pi:1" || o.Resources.Memory != "2Gi" || o.Resources.EphemeralStorage != "2Gi" || *o.ReadyTimeoutSeconds != 90 {
		t.Fatalf("%+v %+v", o, o.Resources)
	}
	if p.Spec.Sandbox.OpenShell.Image != "exec:1" || p.Spec.Sandbox.OpenShell.Resources.Memory != "768Mi" {
		t.Fatal("input profile mutated")
	}
}

func TestResolveProfileWorkspacePersistenceIsWhole(t *testing.T) {
	p := v1.AgentProfile{Spec: v1.AgentProfileSpec{AgentDefaults: v1.AgentDefaults{Workspace: &v1.WorkspaceSpec{
		IdleTimeoutSeconds: ptr(int64(600)),
		Persistence:        &v1.WorkspacePersistenceSpec{Type: "volume", RetentionDays: ptr(int64(7))},
	}}}}
	a := v1.Agent{Spec: v1.AgentSpec{AgentDefaults: v1.AgentDefaults{Workspace: &v1.WorkspaceSpec{
		Persistence: &v1.WorkspacePersistenceSpec{Type: "none"},
	}}}}
	_, got := ResolveProfile(p, a)
	w := got.Spec.Workspace
	if *w.IdleTimeoutSeconds != 600 || w.Persistence.Type != "none" || w.Persistence.RetentionDays != nil {
		t.Fatalf("%+v %+v", w, w.Persistence)
	}
}
