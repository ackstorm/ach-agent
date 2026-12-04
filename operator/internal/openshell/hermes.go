// SPDX-License-Identifier: Apache-2.0

package openshell

import (
	"context"
	"fmt"

	osv1 "github.com/ai-openshell/sdk-go/openshell/v1"
	ostypes "github.com/ai-openshell/sdk-go/openshell/v1/types"
	apiextensionsv1 "k8s.io/apiextensions-apiserver/pkg/apis/apiextensions/v1"
	"k8s.io/apimachinery/pkg/types"
	"sigs.k8s.io/controller-runtime/pkg/client"

	achv1alpha1 "github.com/ackstorm/ach-agent/operator/api/v1alpha1"
)

const (
	// HermesHome is Hermes' state directory on the PVC (mounted at /sandbox/ach).
	HermesHome = volumeMountPath + "/hermes"
	// hermesBinaries may reach the credential proxy: Hermes' interpreter lives under /opt/hermes,
	// which the policy keeps read-only.
	hermesBinaries = "/opt/hermes/**"
	hermesUnit     = "hermes"
	specHashLabel  = "runtime.ach-agent.ackstorm.ai/spec-hash"
	// HermesCommand bypasses the image's /init, which exits for any uid but root and 10000. It
	// downloads the hydrated bundle (config.yaml, ach-skills/, .ach/) from the credential proxy with
	// Hermes' own interpreter (the one binary the reserved rule admits), runs .ach/start.py, which
	// merges the Environment's instructions into SOUL.md, then starts the gateway. A failed step
	// exits and the gateway restarts the sandbox. A proxy older than start.py serves no .ach/.
	HermesCommand = `rm -rf "$HERMES_HOME/ach-skills" "$HERMES_HOME/.ach" && mkdir -p "$HERMES_HOME" "$HOME" && ` +
		`/opt/hermes/.venv/bin/python -c "import os,io,tarfile,urllib.request as u; ` +
		`r=u.Request(os.environ['ACH_PROXY_URL']+'/hermes/bundle', headers={'Authorization':'Bearer '+os.environ['ACH_PROXY_TOKEN']}); ` +
		`tarfile.open(fileobj=io.BytesIO(u.urlopen(r,timeout=120).read())).extractall(os.environ['HERMES_HOME'], filter='data')" && ` +
		`{ [ ! -f "$HERMES_HOME/.ach/start.py" ] || /opt/hermes/.venv/bin/python "$HERMES_HOME/.ach/start.py"; } && ` +
		`exec /opt/hermes/.venv/bin/hermes gateway run`
)

// HermesEndpoint is where a HermesAgent's sandbox serves port: the ExternalName Service to create
// in the HermesAgent's namespace (pointing at GatewayHost) and the URL that resolves through it.
func (o *OpenShell) HermesEndpoint(owner types.NamespacedName, uid types.UID, port int32) (service, url string) {
	sandbox := SandboxName(owner.Name, string(uid), hermesUnit)
	return o.serviceName(sandbox), o.url(owner.Namespace, sandbox, port)
}

// HermesSandbox is one HermesAgent's long-running sandbox.
type HermesSandbox struct {
	Owner     types.NamespacedName
	UID       types.UID
	OpenShell achv1alpha1.OpenShellSpec
	// AgentPolicy is merged over OpenShell.Policy.
	AgentPolicy *apiextensionsv1.JSON
	Volume      achv1alpha1.WorkspaceVolumeSpec
	Env         map[string]string
	ProxyHost   string
	ProxyPort   uint32
	// ExposePort, when set, is the sandbox port the gateway serves at HermesEndpoint (Hermes' A2A
	// server); the caller's bearer passes through to it.
	ExposePort int32
	// Hash labels the sandbox; a sandbox with another hash is replaced.
	Hash string
}

// EnsureHermes creates the HermesAgent's PVC and sandbox, replaces a sandbox whose spec hash
// differs or that the gateway stopped, and reports whether it is Ready (with the gateway's phase
// otherwise). The gateway restarts a workload that exits (RestartPolicy Always); it stops the
// sandbox for good when its supervisor pod is lost, as on a node drain.
func (o *OpenShell) EnsureHermes(ctx context.Context, reader client.Reader, writer client.Client, h HermesSandbox) (bool, string, error) {
	if len(o.Config.CA) == 0 {
		return false, "", errVolumeNeedsTLS
	}
	name := SandboxName(h.Owner.Name, string(h.UID), hermesUnit)
	cctx, cancel := call(ctx)
	s, err := o.gw().Get(cctx, o.Config.Workspace, name)
	cancel()
	switch {
	case err == nil && s.Labels[specHashLabel] != h.Hash:
		_, err := o.removeSandbox(ctx, reader, name)
		return false, "replacing the sandbox for a spec change", err
	case err == nil && s.Status.Phase == ostypes.SandboxStopped:
		_, err := o.removeSandbox(ctx, reader, name)
		return false, "replacing a stopped sandbox", err
	case err == nil:
		return s.Status.Phase == ostypes.SandboxReady, string(s.Status.Phase), nil
	case !osv1.IsNotFound(err):
		return false, "", err
	}
	// The record is gone before its pod: wait for the pod so two never share the PVC.
	if pod, err := o.workloadPod(ctx, reader, name); err != nil || pod != nil {
		return false, "previous sandbox terminating", err
	}
	units := &openShellUnits{OpenShell: o, agent: h.Owner, uid: h.UID, reader: reader, writer: writer}
	claim, err := units.ensureVolume(ctx, h.Owner.Name, &h.Volume, hermesUnit)
	if err != nil {
		return false, "", err
	}
	policy, err := buildPolicy(h.OpenShell.Policy, h.AgentPolicy, h.ProxyHost, h.ProxyPort, []string{hermesBinaries})
	if err != nil {
		return false, "", err
	}
	resources, err := Resources(h.OpenShell.Resources)
	if err != nil {
		return false, "", err
	}
	spec := &ostypes.SandboxSpec{
		Environment:   h.Env,
		Command:       []string{"sh", "-c", HermesCommand},
		Template:      &ostypes.SandboxTemplate{Image: h.OpenShell.Image, Resources: resources, DriverConfig: driverConfig(claim)},
		RestartPolicy: ostypes.SandboxRestartAlways,
		Policy:        policy,
	}
	opts := []ostypes.CreateOption{ostypes.WithLabels(map[string]string{
		AgentUIDLabel: string(h.UID), NameLabel: hermesUnit, specHashLabel: h.Hash,
	})}
	if h.ExposePort > 0 {
		opts = append(opts, ostypes.WithServiceExposures(ostypes.ServiceExposure{
			TargetPort: uint32(h.ExposePort), AuthorizationMode: ostypes.ServiceAuthorizationModeBearerPassthrough,
		}))
	}
	cctx, cancel = call(ctx)
	defer cancel()
	_, err = o.gw().Create(cctx, o.Config.Workspace, name, spec, opts...)
	if err != nil && !osv1.IsAlreadyExists(err) {
		return false, "", fmt.Errorf("create Hermes sandbox: %w", err)
	}
	return false, "sandbox created", nil
}
