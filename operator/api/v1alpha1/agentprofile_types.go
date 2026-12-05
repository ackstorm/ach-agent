// SPDX-License-Identifier: Apache-2.0

package v1alpha1

import (
	corev1 "k8s.io/api/core/v1"
	apiextensionsv1 "k8s.io/apiextensions-apiserver/pkg/apis/apiextensions/v1"
	"k8s.io/apimachinery/pkg/api/resource"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// LocalObjectRef references a resource by name in the CR's namespace.
type LocalObjectRef struct {
	// +kubebuilder:validation:Required
	// +kubebuilder:validation:MinLength=1
	Name string `json:"name"`
}

// AgentDefaults is the runtime set a profile defaults and an agent may override. AgentProfileSpec
// and AgentSpec embed it inline.
// Resolution is a per-field deep merge: a field set on the agent wins, while an omitted
// field inherits from the profile. Slices, maps, and nested blocks are atomic and are not
// recursively merged. The resolvers are the source of truth for this behavior.
type AgentDefaults struct {
	// +optional
	Engine *EngineSpec `json:"engine,omitempty"`
	// +optional
	Limits *LimitsSpec `json:"limits,omitempty"`
	// Workspace is the Harness Workspace/session lifecycle policy (contract §3/§7).
	// +optional
	Workspace *WorkspaceSpec `json:"workspace,omitempty"`
	// Artifacts is the Harness Artifacts policy (contract §8).
	// +optional
	Artifacts *ArtifactsSpec `json:"artifacts,omitempty"`
	// Timezone is the IANA zone (Europe/Madrid) of the current time the agent reads at the start
	// of every run's message. Unset on both the Agent and its profile is UTC.
	// +kubebuilder:validation:MaxLength=64
	// +kubebuilder:validation:Pattern=`^[A-Za-z0-9_+-]+(/[A-Za-z0-9_+-]+)*$`
	// +optional
	Timezone string `json:"timezone,omitempty"`
}

// ThinkingSpec is the normalized reasoning intent each engine translates for itself
// (pi: models.json reasoning + --thinking; opencode: per-call providerOptions).
type ThinkingSpec struct {
	// +optional
	Enabled bool `json:"enabled,omitempty"`
	// +optional
	Effort string `json:"effort,omitempty"`
}

// EngineSpec is the harness-local engine block (config: engine.*): the engine type and its
// env, timeout, compaction and tool deny list. Unset fields are omitted (the harness
// defaults them).
type EngineSpec struct {
	// Type selects the engine. The sandbox image must contain it. Unset means opencode.
	// +optional
	// +kubebuilder:validation:Enum=opencode;pi
	Type *string `json:"type,omitempty"`
	// DenyTools names native engine tools (e.g. question, execute, websearch, webfetch)
	// hidden from the managed agent's model. MCP tools are governed by
	// ach.capability.filter.exclude.tools; a dotted name is MCP syntax and is rejected.
	// +optional
	// +listType=set
	// +kubebuilder:validation:items:Pattern=`^[A-Za-z0-9_-]+$`
	DenyTools []string `json:"denyTools,omitempty"`
	// +optional
	// +kubebuilder:validation:Minimum=1
	StartupTimeoutSeconds *int64 `json:"startupTimeoutSeconds,omitempty"`
	// Compaction configures OpenCode's native context compaction (contract §4). Replaces the
	// retired session.maxTokens/overflow knobs.
	// +optional
	Compaction *CompactionSpec `json:"compaction,omitempty"`
}

// CompactionSpec configures OpenCode's native context compaction (config:
// engine.compaction). Fields stay POINTERS so an agent can override one of
// auto/keep/buffer without restating the others (per-field merge, ResolveCompaction) —
// the wire schema requires all three unconditionally wherever compaction is rendered, but
// that completeness is enforced on the RESOLVED (post-merge) result (RenderEngineV1,
// profile-level required-block CEL below), never by forcing the type itself to be
// all-or-nothing. Explicit false/0 must stay distinguishable from "agent didn't touch this
// field" — a non-pointer bool/int64 cannot express that.
type CompactionSpec struct {
	// +optional
	Auto *bool `json:"auto,omitempty"`
	// Keep is resolved as one atomic sub-block (its only field, tokens, has no independent
	// meaning to override alone) — same convention as Persistence/Session below.
	// +optional
	Keep *CompactionKeepSpec `json:"keep,omitempty"`
	// +optional
	// +kubebuilder:validation:Minimum=0
	Buffer *int64 `json:"buffer,omitempty"`
}

// CompactionKeepSpec is engine.compaction.keep.
type CompactionKeepSpec struct {
	// +optional
	// +kubebuilder:validation:Minimum=0
	Tokens *int64 `json:"tokens,omitempty"`
}

// LimitsSpec bounds invocations (config: limits.*, contract §3). Fields stay POINTERS
// (except MaxSteps, below) so an agent can override one limit without restating the rest —
// per-field merge via ResolveLimits. The wire schema requires every field
// unconditionally, but that completeness is checked on the RESOLVED
// result (RenderLimitsV1), not by forcing the type non-pointer.
type LimitsSpec struct {
	// +optional
	// +kubebuilder:validation:Minimum=1
	MaxActiveWorkspaces *int64 `json:"maxActiveWorkspaces,omitempty"`
	// +optional
	// +kubebuilder:validation:Minimum=1
	MaxConcurrentInvocations *int64 `json:"maxConcurrentInvocations,omitempty"`
	// +optional
	// +kubebuilder:validation:Minimum=1
	MaxInvocationSeconds *int64 `json:"maxInvocationSeconds,omitempty"`
	// +optional
	// +kubebuilder:validation:Minimum=1
	MaxQueuedTotal *int64 `json:"maxQueuedTotal,omitempty"`
	// +optional
	// +kubebuilder:validation:Minimum=1
	IdempotencyWindowSeconds *int64 `json:"idempotencyWindowSeconds,omitempty"`
	// MaxSteps bounds OpenCode steps per invocation (contract §3: no unlimited value). A
	// POINTER like every other field here, so an agent can override one limit (e.g. just
	// maxSteps, or everything EXCEPT maxSteps) without being forced to restate the rest of
	// the block just to satisfy a non-pointer required field — completeness of the full
	// resolved limits block is still enforced, but at RenderLimitsV1 (the merged result),
	// not by forcing every partial override to carry every field.
	// +optional
	// +kubebuilder:validation:Minimum=1
	MaxSteps *int64 `json:"maxSteps,omitempty"`
}

// WorkspacePersistenceSpec is where a Workspace's files and its session HOMEs survive the
// sandbox (contract §7: workspace.persistence): nowhere (none), the install-wide S3 store (s3),
// or one PVC per Workspace that the next sandbox of that Workspace mounts again (volume). One
// type covers both. Resolved as one atomic block: an Agent's block replaces the profile's whole.
// This is the Harness/Storage logical policy — distinct from AgentProfileSpec.Persistence, the
// control pod's PVC.
// +kubebuilder:validation:XValidation:rule="self.type == 'none' ? !has(self.retentionDays) : has(self.retentionDays)",message="persistence.retentionDays is required unless type is none, and forbidden with none"
// +kubebuilder:validation:XValidation:rule="self.type == 'volume' ? has(self.volume) : !has(self.volume)",message="persistence.volume is required with type volume, and forbidden otherwise"
// +kubebuilder:validation:XValidation:rule="!has(self.exclude) || self.type == 's3'",message="persistence.exclude is only valid with type s3"
type WorkspacePersistenceSpec struct {
	// +kubebuilder:validation:Enum=none;s3;volume
	Type string `json:"type"`
	// RetentionDays: with s3 the snapshot lifetime; with volume, how long a Workspace PVC with
	// no sandbox is kept.
	// +optional
	// +kubebuilder:validation:Minimum=1
	RetentionDays *int64 `json:"retentionDays,omitempty"`
	// Volume is the Workspace PVC of type volume. The operator's alone: it is not on the wire.
	// +optional
	Volume *WorkspaceVolumeSpec `json:"volume,omitempty"`
	// Exclude lists Workspace paths left out of the s3 snapshot (type s3 only). A path relative
	// to the Workspace goes when it matches one pattern (`*`, `?`, `[...]`, `**`, as Python's
	// PurePath.full_match); a matched folder goes whole. Session HOMEs are never matched.
	// +optional
	// +kubebuilder:validation:MaxItems=50
	// +kubebuilder:validation:items:MinLength=1
	// +kubebuilder:validation:items:MaxLength=256
	// +kubebuilder:validation:items:XValidation:rule="!self.startsWith('/') && self != '.' && !self.matches('(^|/)[.][.](/|$)')",message="persistence.exclude: a path relative to the Workspace, without '..'"
	Exclude []string `json:"exclude,omitempty"`
}

// WorkspaceVolumeSpec is the PVC the operator creates per Workspace for persistence type volume,
// in the sandbox pod namespace, mounted read-write at /sandbox/ach. Its StorageClass must have
// reclaimPolicy Delete (deleting the Agent then deletes the volumes) and give uid/gid 10001
// write access.
type WorkspaceVolumeSpec struct {
	// Size is the PVC request of Workspace PVCs created after it is set; existing PVCs keep
	// their size.
	Size resource.Quantity `json:"size"`
	// StorageClassName applies to Workspace PVCs created after it is set; empty is the
	// cluster's default class.
	// +optional
	StorageClassName string `json:"storageClassName,omitempty"`
	// AccessMode of new Workspace PVCs; empty is ReadWriteOnce.
	// +optional
	// +kubebuilder:validation:Enum=ReadWriteOnce;ReadWriteMany
	AccessMode string `json:"accessMode,omitempty"`
}

// WorkspaceSessionSpec is workspace.session (contract §7). Pointer fields: per-field merge.
type WorkspaceSessionSpec struct {
	// IdleTimeoutSeconds saves and closes a session this long after its last run; 0 does it
	// as soon as the run ends. Unset, it depends on the channel of that run: 0 for cron, 60
	// for the others.
	// +optional
	// +kubebuilder:validation:Minimum=0
	IdleTimeoutSeconds *int64 `json:"idleTimeoutSeconds,omitempty"`
	// RetentionDays keeps a saved session for at most this many days; it defaults to
	// persistence.retentionDays, must not exceed it, and has no effect with type none.
	// +optional
	// +kubebuilder:validation:Minimum=1
	RetentionDays *int64 `json:"retentionDays,omitempty"`
}

// WorkspaceSpec is the Harness Workspace lifecycle policy (config: workspace.*, contract
// §3/§7). Pointer fields (except where noted) so an agent can override one setting without
// restating the rest — per-field merge via ResolveWorkspace. Completeness of the wire-
// required fields is checked on the RESOLVED result (RenderWorkspaceV1), not by forcing the
// type non-pointer.
// +kubebuilder:validation:XValidation:rule="!has(self.session) || !has(self.session.retentionDays) || !has(self.persistence) || !has(self.persistence.retentionDays) || self.session.retentionDays <= self.persistence.retentionDays",message="session.retentionDays must not exceed persistence.retentionDays"
type WorkspaceSpec struct {
	// IdleTimeoutSeconds closes the Workspace after this long with no work and no open
	// session: 0 closes it at once, -1 never closes it for idleness.
	// +optional
	// +kubebuilder:validation:Minimum=-1
	IdleTimeoutSeconds *int64 `json:"idleTimeoutSeconds,omitempty"`
	// +optional
	// +kubebuilder:validation:Minimum=0
	ShutdownTimeoutSeconds *int64 `json:"shutdownTimeoutSeconds,omitempty"`
	// MaxConcurrentSessions bounds the live sessions in a Workspace: running ones and idle
	// ones whose engine is still up. A session that needs room closes the longest-idle one.
	// A channel with hooks.runStart.control.files: handoff requires this to be 1.
	// +optional
	// +kubebuilder:validation:Minimum=1
	MaxConcurrentSessions *int64 `json:"maxConcurrentSessions,omitempty"`
	// Persistence is atomic: an Agent's block replaces the profile's. Absent means type none.
	// +optional
	Persistence *WorkspacePersistenceSpec `json:"persistence,omitempty"`
	// +optional
	Session *WorkspaceSessionSpec `json:"session,omitempty"`
}

// ArtifactsSpec is the Harness Artifacts policy (config: artifacts.*, contract §8). Enabled
// is a pointer so an unset value can be told from false: an agent overriding just
// maxArtifactBytes/retentionDays must not be forced to also restate enabled. All three merge
// per-field (ResolveArtifacts); completeness of the resolved block is enforced at
// RenderArtifactsV1.
type ArtifactsSpec struct {
	// +optional
	Enabled *bool `json:"enabled,omitempty"`
	// +optional
	// +kubebuilder:validation:Minimum=1
	MaxArtifactBytes *int64 `json:"maxArtifactBytes,omitempty"`
	// +optional
	// +kubebuilder:validation:Minimum=1
	RetentionDays *int64 `json:"retentionDays,omitempty"`
}

// PersistenceSpec configures PVC-backed durable state (config: persistence{enabled,mountPath}).
// +kubebuilder:validation:XValidation:rule="!self.enabled || (has(self.size) && size(self.size) > 0)",message="persistence.size is required when persistence.enabled=true"
type PersistenceSpec struct {
	// +kubebuilder:validation:Required
	Enabled bool `json:"enabled"`
	// +optional
	Size string `json:"size,omitempty"`
	// +optional
	StorageClassName string `json:"storageClassName,omitempty"`
	// +optional
	// +kubebuilder:default="/var/lib/ach-agent"
	MountPath string `json:"mountPath,omitempty"`
	// RetainPolicy controls PVC lifecycle on Agent deletion. Retain → the PVC is created
	// WITHOUT a controller owner-ref, so it survives agent deletion (operator-managed cleanup).
	// +optional
	// +kubebuilder:validation:Enum=Retain;Delete
	RetainPolicy *string `json:"retainPolicy,omitempty"`
}

// ControlSpec is the infrastructure of the control pod every Agent using the profile runs.
type ControlSpec struct {
	// Image is the control image (runtime role control).
	// +kubebuilder:validation:Required
	// +kubebuilder:validation:MinLength=1
	Image string `json:"image"`
	// ServiceAccountName, when set, is an existing ServiceAccount the control pods run as,
	// instead of the per-Agent ach-agent-control-<uid>. The operator does not create, own or
	// delete it: it must already exist in the Agent's namespace.
	// +optional
	// +kubebuilder:validation:MaxLength=63
	// +kubebuilder:validation:Pattern=`^[a-z0-9]([-a-z0-9]*[a-z0-9])?$`
	ServiceAccountName string `json:"serviceAccountName,omitempty"`
	// +optional
	Resources *corev1.ResourceRequirements `json:"resources,omitempty"`
	// +optional
	NodeSelector map[string]string `json:"nodeSelector,omitempty"`
	// +optional
	Tolerations []corev1.Toleration `json:"tolerations,omitempty"`
	// +optional
	ImagePullSecrets []corev1.LocalObjectReference `json:"imagePullSecrets,omitempty"`
	// Env are pod-level environment variables inherited by Agents using this profile.
	// Reserved ACH_* names are forbidden because the operator owns that namespace. Only
	// literal values and secretKeyRef sources are supported.
	// +optional
	// +listType=map
	// +listMapKey=name
	// +kubebuilder:validation:XValidation:rule="self.all(e, !e.name.startsWith('ACH_'))",message="env must not set reserved ACH_* vars"
	// +kubebuilder:validation:XValidation:rule="self.all(e, !has(e.valueFrom) || (has(e.valueFrom.secretKeyRef) && !has(e.valueFrom.configMapKeyRef) && !has(e.valueFrom.fieldRef) && !has(e.valueFrom.resourceFieldRef) && !has(e.valueFrom.fileKeyRef)))",message="env valueFrom supports only secretKeyRef"
	// +kubebuilder:validation:XValidation:rule="self.all(e, !has(e.valueFrom) || !has(e.value) || e.value == '')",message="env value and valueFrom are mutually exclusive"
	Env []corev1.EnvVar `json:"env,omitempty"`
	// TerminationGracePeriodSeconds must be at least workspace.shutdownTimeoutSeconds + 15
	// (the runtime drain plus margin); the operator reports InvalidGracePeriod otherwise.
	// +optional
	// +kubebuilder:validation:Minimum=0
	TerminationGracePeriodSeconds *int64 `json:"terminationGracePeriodSeconds,omitempty"`
	// Persistence is the control unit's PVC.
	// +optional
	Persistence *PersistenceSpec `json:"persistence,omitempty"`
}

// SandboxResources maps onto the OpenShell sandbox template resources.
type SandboxResources struct {
	// +optional
	// +kubebuilder:validation:Pattern=`^(\+|-)?(([0-9]+(\.[0-9]*)?)|(\.[0-9]+))(([KMGTPE]i)|[numkMGTPE]|([eE](\+|-)?(([0-9]+(\.[0-9]*)?)|(\.[0-9]+))))?$`
	CPU string `json:"cpu,omitempty"`
	// +optional
	// +kubebuilder:validation:Pattern=`^(\+|-)?(([0-9]+(\.[0-9]*)?)|(\.[0-9]+))(([KMGTPE]i)|[numkMGTPE]|([eE](\+|-)?(([0-9]+(\.[0-9]*)?)|(\.[0-9]+))))?$`
	Memory string `json:"memory,omitempty"`
	// +optional
	// +kubebuilder:validation:Pattern=`^(\+|-)?(([0-9]+(\.[0-9]*)?)|(\.[0-9]+))(([KMGTPE]i)|[numkMGTPE]|([eE](\+|-)?(([0-9]+(\.[0-9]*)?)|(\.[0-9]+))))?$`
	EphemeralStorage string `json:"ephemeralStorage,omitempty"`
}

// OpenShellSpec is the OpenShell sandbox every Workspace of the profile's Agents runs in.
type OpenShellSpec struct {
	// +kubebuilder:validation:Required
	// +kubebuilder:validation:MinLength=1
	Image string `json:"image"`
	// +optional
	Resources *SandboxResources `json:"resources,omitempty"`
	// ReadyTimeoutSeconds is how long a new sandbox has to become ready, rendered as the
	// control config's workspace.readyTimeoutSeconds. Omitted: the runtime default.
	// +kubebuilder:validation:Minimum=1
	// +optional
	ReadyTimeoutSeconds *int64 `json:"readyTimeoutSeconds,omitempty"`
	// Policy is the OpenShell sandbox policy (snake_case proto JSON), merged under the
	// Agent's own policy. Rule names starting with ach-agent- are reserved.
	// +optional
	// +kubebuilder:pruning:PreserveUnknownFields
	// +kubebuilder:validation:Type=object
	Policy *apiextensionsv1.JSON `json:"policy,omitempty"`
}

// ProfileSandboxSpec selects the sandbox. OpenShell is the only one; another sandbox later
// becomes a sibling block.
type ProfileSandboxSpec struct {
	// +kubebuilder:validation:Required
	OpenShell OpenShellSpec `json:"openshell"`
	// ForwardEnv selects literal-valued names from the merged env for the sandbox of every Agent
	// of the profile that sets none: the engine and the sandbox hooks get them. A secretKeyRef, a
	// reserved name or a name absent from the merged env is a configuration error.
	// +optional
	ForwardEnv []string `json:"forwardEnv,omitempty"`
}

// AgentProfileSpec is how its Agents run: the control pod, the sandbox and the runtime defaults
// (engine, limits, workspace, artifacts). An Agent overrides any of them except control, where
// only env merges (spec.env); what the Agent is (capability, prompt, channels, ...) is set on the
// Agent only.
type AgentProfileSpec struct {
	// +kubebuilder:validation:Required
	Control ControlSpec `json:"control"`
	// +kubebuilder:validation:Required
	Sandbox       ProfileSandboxSpec `json:"sandbox"`
	AgentDefaults `json:",inline"`
}

// AgentProfileStatus is minimal: profiles are read by Agent and have no side effects.
type AgentProfileStatus struct {
	// +optional
	ObservedGeneration int64 `json:"observedGeneration,omitempty"`
}

// +kubebuilder:object:root=true
// +kubebuilder:subresource:status
// +kubebuilder:resource:scope=Namespaced
// +kubebuilder:printcolumn:name="Image",type=string,JSONPath=".spec.control.image"
// +kubebuilder:printcolumn:name="Age",type=date,JSONPath=".metadata.creationTimestamp"
// +kubebuilder:validation:XValidation:rule="size(self.metadata.name) <= 50",message="AgentProfile name must be <= 50 chars (operator derives <=63-char child names)"
// +kubebuilder:validation:XValidation:rule="has(self.spec.sandbox) && has(self.spec.sandbox.openshell) && has(self.spec.sandbox.openshell.image) && size(self.spec.sandbox.openshell.image) > 0",message="spec.sandbox.openshell.image is required (nonempty)"
// +kubebuilder:validation:XValidation:rule="has(self.spec.limits)",message="spec.limits is required — it is the only place a profile is guaranteed to set limits.maxSteps, which the runtime requires on every agent (positive, never unlimited)"
// +kubebuilder:validation:XValidation:rule="has(self.spec.engine) && has(self.spec.engine.compaction)",message="spec.engine.compaction is required — the wire schema requires it unconditionally and no harness default is published"
// +kubebuilder:validation:XValidation:rule="has(self.spec.workspace)",message="spec.workspace is required — the wire schema requires every workspace.* field unconditionally"
// +kubebuilder:validation:XValidation:rule="has(self.spec.artifacts)",message="spec.artifacts is required — the wire schema requires every artifacts.* field unconditionally"

// AgentProfile is the reusable infrastructure and defaults for a class of Agents.
type AgentProfile struct {
	metav1.TypeMeta   `json:",inline"`
	metav1.ObjectMeta `json:"metadata,omitempty"`

	Spec   AgentProfileSpec   `json:"spec,omitempty"`
	Status AgentProfileStatus `json:"status,omitempty"`
}

// +kubebuilder:object:root=true

// AgentProfileList contains a list of AgentProfile.
type AgentProfileList struct {
	metav1.TypeMeta `json:",inline"`
	metav1.ListMeta `json:"metadata,omitempty"`
	Items           []AgentProfile `json:"items"`
}

func init() {
	SchemeBuilder.Register(&AgentProfile{}, &AgentProfileList{})
}
