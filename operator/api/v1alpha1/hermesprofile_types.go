// SPDX-License-Identifier: Apache-2.0

package v1alpha1

import (
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// HermesProxySpec is the per-HermesAgent pod that holds every credential Hermes uses.
type HermesProxySpec struct {
	// Image is the ach-agent control image; the proxy runs `ach-runtime credential-proxy`.
	// +kubebuilder:validation:Required
	// +kubebuilder:validation:MinLength=1
	Image string `json:"image"`
	// ServiceAccountName runs the proxy pod; with tokenExchange the KeyGrant names it as
	// <namespace>/<serviceAccountName>.
	// +kubebuilder:validation:Required
	// +kubebuilder:validation:MinLength=1
	ServiceAccountName string `json:"serviceAccountName"`
	// +optional
	Resources *corev1.ResourceRequirements `json:"resources,omitempty"`
	// +optional
	NodeSelector map[string]string `json:"nodeSelector,omitempty"`
	// +optional
	Tolerations []corev1.Toleration `json:"tolerations,omitempty"`
	// +optional
	ImagePullSecrets []corev1.LocalObjectReference `json:"imagePullSecrets,omitempty"`
}

// HermesProfileSandboxSpec selects the sandbox. OpenShell is the only one.
type HermesProfileSandboxSpec struct {
	// +kubebuilder:validation:Required
	OpenShell OpenShellSpec `json:"openshell"`
}

// HermesProfileSpec is how its HermesAgents run. A HermesAgent overrides the sandbox and the
// persistence; what it is (capability, voice, config, secrets) is set on the HermesAgent only.
type HermesProfileSpec struct {
	// +kubebuilder:validation:Required
	Proxy HermesProxySpec `json:"proxy"`
	// Sandbox is the OpenShell sandbox every HermesAgent of the profile runs in.
	// +kubebuilder:validation:Required
	Sandbox HermesProfileSandboxSpec `json:"sandbox"`
	// +optional
	Persistence *HermesPersistenceSpec `json:"persistence,omitempty"`
}

// HermesProfileStatus is minimal: profiles are read by HermesAgent and have no side effects.
type HermesProfileStatus struct {
	// +optional
	ObservedGeneration int64 `json:"observedGeneration,omitempty"`
}

// +kubebuilder:object:root=true
// +kubebuilder:subresource:status
// +kubebuilder:resource:scope=Namespaced
// +kubebuilder:printcolumn:name="Image",type=string,JSONPath=".spec.proxy.image"
// +kubebuilder:printcolumn:name="Age",type=date,JSONPath=".metadata.creationTimestamp"

// HermesProfile is the reusable infrastructure for a class of HermesAgents.
type HermesProfile struct {
	metav1.TypeMeta   `json:",inline"`
	metav1.ObjectMeta `json:"metadata,omitempty"`

	Spec   HermesProfileSpec   `json:"spec,omitempty"`
	Status HermesProfileStatus `json:"status,omitempty"`
}

// +kubebuilder:object:root=true

// HermesProfileList contains a list of HermesProfile.
type HermesProfileList struct {
	metav1.TypeMeta `json:",inline"`
	metav1.ListMeta `json:"metadata,omitempty"`
	Items           []HermesProfile `json:"items"`
}

func init() {
	SchemeBuilder.Register(&HermesProfile{}, &HermesProfileList{})
}
