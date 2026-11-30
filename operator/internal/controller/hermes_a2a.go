// SPDX-License-Identifier: Apache-2.0

package controller

import (
	"context"
	"fmt"
	"strings"

	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	gatewayv1 "sigs.k8s.io/gateway-api/apis/v1"

	achv1alpha1 "github.com/ackstorm/ach-agent/operator/api/v1alpha1"
)

const (
	// hermesA2APort is where Hermes' A2A server listens in the sandbox.
	hermesA2APort = 9900
	// hermesA2APeer is the name Hermes knows the proxy by.
	hermesA2APeer = "ach-proxy"
)

func a2aChannel(h *achv1alpha1.HermesAgent) *achv1alpha1.HermesChannelSpec {
	for i := range h.Spec.Channels {
		if h.Spec.Channels[i].A2A != nil {
			return &h.Spec.Channels[i]
		}
	}
	return nil
}

// hermesA2APublicURL is the URL Hermes' Agent Card advertises: the route when there is one, else
// the proxy's Service.
func hermesA2APublicURL(h *achv1alpha1.HermesAgent, channel string) string {
	if e := h.Spec.Expose; e != nil && e.Route != nil {
		return fmt.Sprintf("https://%s%s/channels/%s/", e.Route.Hostname, strings.TrimSuffix(e.Route.Path, "/"), channel)
	}
	return fmt.Sprintf("http://%s:%d/channels/%s/", hermesProxyHost(h), hermesProxyPort, channel)
}

// reconcileA2AService creates, with an a2a channel, the ExternalName Service through which the
// proxy's URL for the sandbox's A2A port resolves to the OpenShell gateway, and deletes it
// without one.
func (r *HermesAgentReconciler) reconcileA2AService(ctx context.Context, h *achv1alpha1.HermesAgent, name string) error {
	svc := &corev1.Service{ObjectMeta: metav1.ObjectMeta{Name: name, Namespace: h.Namespace}}
	if a2aChannel(h) == nil {
		return pruneOwned(ctx, r.Client, h, svc)
	}
	_, err := controllerutil.CreateOrUpdate(ctx, r.Client, svc, func() error {
		svc.Labels = map[string]string{hermesLabelKey: h.Name, componentLabelKey: "a2a-sandbox"}
		svc.Spec = corev1.ServiceSpec{Type: corev1.ServiceTypeExternalName, ExternalName: r.Sandboxes.Config.GatewayHost}
		return controllerutil.SetControllerReference(h, svc, r.Scheme)
	})
	return err
}

// reconcileHermesRoute applies the HTTPRoute that publishes /channels/ of the proxy, or deletes
// the one this HermesAgent owns when expose.route is unset. It returns a status reason and
// message when it cannot.
func (r *HermesAgentReconciler) reconcileHermesRoute(ctx context.Context, h *achv1alpha1.HermesAgent) (string, string, error) {
	meta := metav1.ObjectMeta{Name: hermesProxyName(h), Namespace: h.Namespace, Labels: hermesLabels(h)}
	e := h.Spec.Expose
	if e == nil || e.Route == nil {
		if !r.HTTPRouteAvailable {
			return "", "", nil
		}
		return "", "", pruneOwned(ctx, r.Client, h, &gatewayv1.HTTPRoute{ObjectMeta: meta})
	}
	if !r.HTTPRouteAvailable {
		return "RouteUnsupported", "expose.route needs the Gateway API HTTPRoute CRD (gateway.networking.k8s.io/v1)", nil
	}
	if r.RouteParent.Name == "" && e.Route.ParentRef == nil {
		return "RouteUnsupported", "expose.route has no parentRef and the operator has no default Gateway (ACH_AGENT_ROUTE_PARENT_NAME)", nil
	}
	desired := httpRoute(e.Route, r.RouteParent, "/channels/", meta, hermesProxyName(h), hermesProxyPort)
	route := &gatewayv1.HTTPRoute{ObjectMeta: metav1.ObjectMeta{Name: meta.Name, Namespace: meta.Namespace}}
	if _, err := controllerutil.CreateOrUpdate(ctx, r.Client, route, func() error {
		route.Labels = desired.Labels
		route.Spec = desired.Spec
		return controllerutil.SetControllerReference(h, route, r.Scheme)
	}); err != nil {
		return "RouteFailed", fmt.Sprintf("apply HTTPRoute %s: %v", meta.Name, err), nil
	}
	return "", "", nil
}
