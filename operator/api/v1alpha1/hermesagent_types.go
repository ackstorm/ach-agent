// SPDX-License-Identifier: Apache-2.0

package v1alpha1

import (
	apiextensionsv1 "k8s.io/apiextensions-apiserver/pkg/apis/apiextensions/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// HermesPersistenceSpec is the PVC that holds Hermes' home: memory, skills, sessions, cron jobs.
type HermesPersistenceSpec struct {
	// +kubebuilder:validation:Required
	Volume WorkspaceVolumeSpec `json:"volume"`
}

// HermesTTSSpec is the model Hermes speaks with, served by the capability server
// (OpenAI /v1/audio/speech).
type HermesTTSSpec struct {
	// +kubebuilder:validation:Required
	// +kubebuilder:validation:MinLength=1
	Model string `json:"model"`
	// +optional
	Voice string `json:"voice,omitempty"`
	// Instructions is the speaking style. Hermes' own per-call instructions are appended to it.
	// +optional
	Instructions string `json:"instructions,omitempty"`
	// InstructionsMode is how instructions reach the model: `instructions` sends the OpenAI field;
	// `inline` prefixes the text with <instructions>…</instructions>, for models that ignore the
	// field but follow inline markup (Gemini TTS behind LiteLLM).
	// +optional
	// +kubebuilder:default=instructions
	// +kubebuilder:validation:Enum=instructions;inline
	InstructionsMode string `json:"instructionsMode,omitempty"`
}

// HermesSTTSpec is the model Hermes transcribes voice with (OpenAI /v1/audio/transcriptions).
type HermesSTTSpec struct {
	// +kubebuilder:validation:Required
	// +kubebuilder:validation:MinLength=1
	Model string `json:"model"`
}

// ChannelTokenSpec is a platform token. The credential proxy holds it; Hermes gets the proxy's
// bearer in its place.
type ChannelTokenSpec struct {
	// +kubebuilder:validation:Required
	SecretRef SecretKeyRef `json:"secretRef"`
}

// HermesTelegramSpec is a Telegram bot. Hermes reaches the Bot API, files included, through the
// credential proxy.
type HermesTelegramSpec struct {
	// +kubebuilder:validation:Required
	BotToken ChannelTokenSpec `json:"botToken"`
	// AllowedUsers are the Telegram user ids Hermes answers.
	// +optional
	AllowedUsers []string `json:"allowedUsers,omitempty"`
	// +optional
	HomeChannel string `json:"homeChannel,omitempty"`
}

// HermesExposeSpec publishes Hermes' inbound channels outside the cluster. In the cluster they are
// at the credential proxy's Service, /channels/<name>/.
type HermesExposeSpec struct {
	// Route publishes route.hostname + route.path + /channels/ of the credential proxy; nothing
	// else of the proxy.
	// +optional
	Route *RouteSpec `json:"route,omitempty"`
}

// HermesAgentSandboxSpec overrides the HermesProfile's sandbox, per field.
type HermesAgentSandboxSpec struct {
	// +optional
	OpenShell *AgentOpenShellSpec `json:"openshell,omitempty"`
}

// HermesChannelSpec is one platform Hermes listens on.
// +kubebuilder:validation:XValidation:rule="(self.type == 'telegram') == has(self.telegram) && (self.type == 'a2a') == has(self.a2a)",message="channel sets exactly the block its type names"
type HermesChannelSpec struct {
	// +kubebuilder:validation:Required
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=63
	Name string `json:"name"`
	// +kubebuilder:validation:Required
	// +kubebuilder:validation:Enum=telegram;a2a
	// +kubebuilder:validation:MaxLength=32
	Type string `json:"type"`
	// +optional
	Telegram *HermesTelegramSpec `json:"telegram,omitempty"`
	// A2A makes Hermes callable over A2A at /channels/<name>/: callers authenticate at the
	// credential proxy with auth.header; the proxy reaches Hermes' A2A server in the sandbox.
	// +optional
	A2A *A2ASpec `json:"a2a,omitempty"`
}

// HermesAgentSpec runs NousResearch Hermes Agent (`hermes gateway run`) as a long-running
// OpenShell sandbox. Its model, MCP and voice calls go through a credential proxy that holds
// every credential, with or without ACH, as an Agent's control pod does.
// +kubebuilder:validation:XValidation:rule="!has(self.expose) || !has(self.expose.route) || (has(self.channels) && self.channels.exists(c, c.type == 'a2a'))",message="expose.route publishes the a2a channel: add one"
// +kubebuilder:validation:XValidation:rule="self.capabilityServer == 'standalone' ? (has(self.standalone) && !has(self.ach)) : (has(self.ach) && !has(self.standalone))",message="capabilityServer selects exactly one of standalone/ach"
type HermesAgentSpec struct {
	// +kubebuilder:validation:Required
	ProfileRef LocalObjectRef `json:"profileRef"`
	// CapabilityServer selects where the model and tools come from.
	// +kubebuilder:default=standalone
	// +kubebuilder:validation:Enum=standalone;ach
	CapabilityServer string `json:"capabilityServer,omitempty"`
	// Standalone is the model and MCP servers, configured directly. Only `api: openai` and no
	// `params`: Hermes speaks the OpenAI wire.
	// +optional
	Standalone *StandaloneSpec `json:"standalone,omitempty"`
	// Ach hydrates the model, MCP servers, skills and instructions from an ACH Environment.
	// +optional
	Ach *AchServerSpec `json:"ach,omitempty"`
	// +optional
	TTS *HermesTTSSpec `json:"tts,omitempty"`
	// +optional
	STT *HermesSTTSpec `json:"stt,omitempty"`
	// Config is Hermes' config.yaml. The keys the operator sets (model, tts and stt endpoints and
	// models, the capability's MCP servers, the skills directory) are rewritten on top of it at
	// every sandbox start.
	// +optional
	// +kubebuilder:pruning:PreserveUnknownFields
	// +kubebuilder:validation:Schemaless
	// +kubebuilder:validation:Type=object
	Config *apiextensionsv1.JSON `json:"config,omitempty"`
	// Channels are the platforms Hermes listens on, at most one per type. Their credentials stay
	// in the credential proxy.
	// +optional
	// +listType=map
	// +listMapKey=name
	// +kubebuilder:validation:MaxItems=4
	// +kubebuilder:validation:XValidation:rule="self.all(a, self.exists_one(b, b.type == a.type))",message="at most one channel per type"
	Channels []HermesChannelSpec `json:"channels,omitempty"`
	// +optional
	Expose *HermesExposeSpec `json:"expose,omitempty"`
	// SecretRef names a Secret whose keys reach Hermes as environment variables. Its values are
	// inside the sandbox: Hermes settings, not credentials. It cannot set the env of a configured
	// channel.
	// +optional
	SecretRef *LocalObjectRef `json:"secretRef,omitempty"`
	// Sandbox overrides the profile's sandbox, per field.
	// +optional
	Sandbox *HermesAgentSandboxSpec `json:"sandbox,omitempty"`
	// Persistence replaces the profile's whole. One of them must set it.
	// +optional
	Persistence *HermesPersistenceSpec `json:"persistence,omitempty"`
}

type HermesAgentStatus struct {
	// +optional
	ObservedGeneration int64 `json:"observedGeneration,omitempty"`
	// +optional
	// +listType=map
	// +listMapKey=type
	Conditions []metav1.Condition `json:"conditions,omitempty"`
}

// +kubebuilder:object:root=true
// +kubebuilder:subresource:status
// +kubebuilder:resource:scope=Namespaced
// +kubebuilder:printcolumn:name="Ready",type=string,JSONPath=".status.conditions[?(@.type=='Ready')].status"
// +kubebuilder:printcolumn:name="Reason",type=string,JSONPath=".status.conditions[?(@.type=='Ready')].reason"
// +kubebuilder:printcolumn:name="Age",type=date,JSONPath=".metadata.creationTimestamp"

type HermesAgent struct {
	metav1.TypeMeta   `json:",inline"`
	metav1.ObjectMeta `json:"metadata,omitempty"`

	Spec   HermesAgentSpec   `json:"spec,omitempty"`
	Status HermesAgentStatus `json:"status,omitempty"`
}

// +kubebuilder:object:root=true

type HermesAgentList struct {
	metav1.TypeMeta `json:",inline"`
	metav1.ListMeta `json:"metadata,omitempty"`
	Items           []HermesAgent `json:"items"`
}

func init() {
	SchemeBuilder.Register(&HermesAgent{}, &HermesAgentList{})
}
