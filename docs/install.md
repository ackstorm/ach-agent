# Install

ach-agent needs, in order: an Istio ambient mesh, the agent-sandbox controller, an OpenShell gateway
behind a mesh policy, then the operator chart. All versions below are the tested ones.

The cluster's CNI must enforce NetworkPolicy (on EKS, the VPC CNI addon with `enableNetworkPolicy`).
A sandbox's egress lockdown is the OpenShell driver's deny-all NetworkPolicy; without enforcement it
reaches any IP.

## 1. Istio ambient 1.28.3

```bash
helm repo add istio https://blob.istio.io/istio-release/charts --force-update
helm upgrade --install istio-base istio/base --version 1.28.3 -n istio-system --create-namespace --wait
helm upgrade --install istiod istio/istiod --version 1.28.3 -n istio-system --set profile=ambient --wait
helm upgrade --install istio-cni istio/cni --version 1.28.3 -n istio-system \
  --set profile=ambient --set ambient.dnsCapture=false --wait
helm upgrade --install ztunnel istio/ztunnel --version 1.28.3 -n istio-system --wait
```

`ambient.dnsCapture=false` is required: ztunnel's DNS proxy answers the sandbox supervisor's TCP DNS
probe with a malformed reply, so sandboxes never become ready.

## 2. agent-sandbox v1.0.8

```bash
kubectl apply --server-side -f https://github.com/kubernetes-sigs/agent-sandbox/releases/download/v1.0.8/sandbox-with-extensions.yaml
kubectl -n agent-sandbox-system rollout status deploy/agent-sandbox-controller --timeout=300s
```

## 3. OpenShell 0.1.14

```bash
kubectl create namespace openshell
kubectl label namespace openshell istio.io/dataplane-mode=ambient
helm upgrade --install openshell oci://quay.io/ai-openshell/charts/openshell --version 0.1.14 \
  -n openshell -f test/e2e/openshell-values.yaml --wait --timeout 6m
```

The values (`test/e2e/openshell-values.yaml`):

- `server.disableTls` and `server.auth.allowUnauthenticatedUsers`: the gateway speaks plaintext and
  trusts every caller. This is safe only because step 4 restricts who can reach it. To have the
  gateway itself refuse every caller but the operator, see [Gateway mTLS](#gateway-mtls-optional).
- `server.sandboxUid` / `sandboxGid` `10001`: the execution image runs as 10001, and OpenShell needs
  the agent and the sandbox to share one UID.
- `pkiInitJob.serverDnsNames`: a wildcard SAN `*.<agent namespace>.svc.cluster.local` per Agent
  namespace, so the gateway routes the per-sandbox ExternalName Services the operator creates.
- `gatewayConfig."openshell.gateway".enable_gateway_service_routing: true`: the operator reaches every
  sandbox through those gateway-routed URLs, and the chart turns the routing off by default.
- `gatewayConfig."openshell.drivers.kubernetes".workspace_volume: empty_dir`: a sandbox's `/sandbox` is an
  emptyDir, not a PVC. `server.workspaceDefaultStorageSize` is its size limit; keep it above every profile's
  `ephemeralStorage`, so that one is the limit that applies.

## 4. Mesh policy

Replace `<AGENT_NAMESPACE>` in `docs/mesh/openshell-mesh.yaml` with each Agent namespace and apply it.
It enforces STRICT mTLS, admits only the operator ServiceAccount, the sandbox ServiceAccount and the
Agent namespaces to the gateway, and allows ambient HBONE (TCP 15008) and kubelet probes (Istio's fixed
link-local SNAT address) through the NetworkPolicy.
Label every Agent namespace `istio.io/dataplane-mode=ambient`.

## 5. Operator

```bash
helm install ach-agent oci://ghcr.io/ackstorm/charts/ach-agent --version 0.9.6 \
  -n ach-agent-system --create-namespace \
  --set openshell.gateway=http://openshell.openshell.svc.cluster.local:8080
```

The chart refuses to render unless `openshell.gateway` is set.
It also installs a ValidatingAdmissionPolicy that limits the operator to Opaque Secrets named
`ach-agent-key-*` (`admissionPolicy.enabled=false` disables it).

### Gateway mTLS (optional)

With mTLS the gateway refuses every caller of its API except the operator, which presents a client
certificate with `OU=operator`. The mesh policy (step 4) stays: the sandbox service path on the same
port has no gateway authentication. Every certificate comes from an OpenShell CA in cert-manager and
is valid 30 years (`duration: 262800h`). The whole PKI, the operator's certificate included, lives in
namespace `openshell` behind namespaced Issuers. Who can mint an `OU=operator` certificate:

- anyone who can read Secrets in `openshell`: the CA key is in Secret `openshell-ca`. This includes
  the ach-agent operator, whose ClusterRole reads Secrets in every namespace;
- anyone who can create Pods, Certificates or CertificateRequests in `openshell` (a Pod can mount
  `openshell-ca`; cert-manager approves every CertificateRequest unless approver-policy is installed).

Keep those rights to the gateway's administrators. Nothing a sandbox runs as may hold them: the
sandbox workloads run in `openshell` as ServiceAccount `openshell-sandbox`, next to the PKI Secrets,
and must not read Secrets or create Pods, Certificates or CertificateRequests there. The same holds
for any sandbox volume configuration: it must never be able to mount a Secret volume.

1. cert-manager v1.19.1:

   ```bash
   helm repo add jetstack https://charts.jetstack.io --force-update
   helm upgrade --install cert-manager jetstack/cert-manager --version v1.19.1 -n cert-manager \
     --create-namespace --set crds.enabled=true --wait
   ```

2. The PKI, before the OpenShell chart. Replace `<AGENT_NAMESPACE>` in `docs/mesh/openshell-pki.yaml`
   (one `dnsNames` entry per Agent namespace in `openshell-server`, the same names as
   `pkiInitJob.serverDnsNames`):

   ```bash
   sed "s/<AGENT_NAMESPACE>/ach-agent/" docs/mesh/openshell-pki.yaml | kubectl apply -f -
   kubectl -n openshell wait --for=condition=Ready certificate/openshell-server certificate/openshell-client \
     certificate/ach-agent-operator --timeout=180s
   ```

3. OpenShell with `test/e2e/openshell-tls-values.yaml` layered after `test/e2e/openshell-values.yaml`
   (the values of [OpenShell](#3-openshell-0114)):

   ```bash
   helm upgrade --install openshell oci://quay.io/ai-openshell/charts/openshell --version 0.1.14 \
     -n openshell -f test/e2e/openshell-values.yaml -f test/e2e/openshell-tls-values.yaml --wait --timeout 6m
   ```

4. The operator with an `https://` gateway and its certificate Secret:

   ```bash
   helm upgrade --install ach-agent oci://ghcr.io/ackstorm/charts/ach-agent --version <version> \
     -n ach-agent-system \
     --set openshell.gateway=https://openshell.openshell.svc.cluster.local:8080 \
     --set openshell.tls.secret.namespace=openshell --set openshell.tls.secret.name=ach-agent-operator-tls
   ```

   The chart lets the operator read that one Secret (a Role in `openshell`); the operator reads it at
   start and fails to start without it. The sandbox URLs become `https://`. Control pods trust the
   OpenShell CA for those URLs only (`ACH_AGENT_EXECUTION_CA_PEM`); every other connection keeps the
   system trust store.

Switching an existing install (cert-manager installed, as in item 1):

1. Delete the Secrets the OpenShell chart's certgen hook created, then apply the PKI (item 2):

   ```bash
   kubectl -n openshell delete secret openshell-server-tls openshell-client-tls
   ```

   cert-manager keeps an existing Secret whose certificate matches its Certificate's spec, whichever
   CA signed it. It re-issues the certgen `openshell-server-tls` (its names differ), but keeps the
   certgen `openshell-client-tls`, signed by the certgen CA: sandbox supervisors then fail the TLS
   handshake with the gateway (`UnknownCA`) and no sandbox becomes ready. Keep `openshell-jwt-keys`.
2. Change the OpenShell values and the operator values (items 3 and 4) in the same rollout. The
   gateway restarts with TLS and refuses the plaintext supervisors of the sandboxes running at the
   time; it drops those sandboxes, as on any gateway restart, and control creates new ones on the
   Agent's next event. A sandbox created before the switch that still runs answers 412 until control
   recreates it; deleting its pods in `openshell` forces that.

A new Agent namespace adds a `dnsNames` entry to `openshell-server` and to `pkiInitJob.serverDnsNames`.

### Storage server

With a bucket configured and `storage.enabled` (the default), the chart runs one storage server,
`ach-agent-storage` (SeaweedFS), in every namespace listed in `storage.namespaces`. Control pods in that
namespace save and restore workspaces and sessions through it; it keeps them on its volume and
replicates them to a real bucket in the background: AWS S3 (`storage.remote.type: s3`, the default) or
Google Cloud Storage (`gcs`). A save is done once the storage server has it.

```bash
helm upgrade --install ach-agent oci://ghcr.io/ackstorm/charts/ach-agent --version <version> \
  -n ach-agent-system \
  --set openshell.gateway=http://openshell.openshell.svc.cluster.local:8080 \
  --set openshell.insecurePlaintext=true \
  --set runtime.storage.s3.bucket=<bucket> --set runtime.storage.s3.region=<region> \
  --set 'storage.namespaces={ach-agent}'
```

`openshell.insecurePlaintext=true` is required to run the gateway plaintext behind the mesh: it
acknowledges that the gateway is unauthenticated. Prefer [Gateway mTLS](#gateway-mtls-optional),
which sets `openshell.tls.secret` instead and needs no such flag.

| Value | Default | Notes |
|-------|---------|-------|
| `storage.enabled` | `true` | `false` keeps control pods on S3 directly, with their own credentials. Drain the storage server first (below). |
| `storage.namespaces` | `[]` | The Agent namespaces; required when a bucket is set. Every Agent namespace must be listed: an Agent in another namespace waits for the Secret `ach-agent-storage-s3` (`SecretsResolved=False`). |
| `storage.remote.type` | `s3` | `s3` replicates to `runtime.storage.s3.bucket`; `gcs` to `storage.remote.gcs.bucket`. |
| `storage.remote.gcs.{bucket,project,prefix,credentialsSecret}` | `prefix: ach` | GCS only; `project` is required. `credentialsSecret` names an existing Secret with the key `credentials.json` (a service account key); leave it empty for Workload Identity. |
| `storage.serviceAccount.annotations` | `{}` | Annotations on the ServiceAccount `ach-agent-storage`, for example `iam.gke.io/gcp-service-account` for GKE Workload Identity. |
| `storage.size`, `storage.storageClass` | `50Gi`, cluster default | A cache of the bucket plus what S3 does not have yet: size it for the backlog of an S3 outage. A StatefulSet cannot resize its claim; grow the PVC by hand. |
| `storage.evictThreshold` | `0.8` | Above this disk usage the server drops data already in S3, oldest first; a later read fetches it again. Data not yet in S3 is never dropped. |
| `storage.image` | SeaweedFS 4.51, pinned by digest | 4.51 or newer: 4.48 never marks objects written through the server as replicated, so it never evicts them. Run `make storage-smoke` before changing it. |

- **S3.** The storage server replicates to `runtime.storage.s3.bucket` in `region`, at `endpointUrl`
  (default `https://s3.<region>.amazonaws.com`). It is the only component with AWS credentials, from the
  default AWS chain: on EKS, one Pod Identity association per namespace for the ServiceAccount
  `ach-agent-storage`, with the bucket policy the control ServiceAccount had; remove the association on the
  control ServiceAccount after the switch. `runtime.storage.s3.credentialsSecret` instead names a Secret
  with `AWS_ACCESS_KEY_ID` and `AWS_SECRET_ACCESS_KEY` (optionally `AWS_SESSION_TOKEN`) in each listed
  namespace.
  With a bucket configured, every agent's control gets the storage settings, so this Secret must exist in every
  agent namespace, not only for agents with persistent storage.
- **GCS.** With `storage.remote.type=gcs` the storage server replicates to `storage.remote.gcs.bucket`
  with Application Default Credentials: on GKE, Workload Identity, binding a Google service account with
  access to the bucket to `<namespace>/ach-agent-storage` and setting
  `storage.serviceAccount.annotations."iam.gke.io/gcp-service-account"`; elsewhere, the key Secret in
  `storage.remote.gcs.credentialsSecret`. Control pods still speak S3 to the storage server, which names
  its bucket after the GCS bucket and keeps the same keys under `prefix`, so GCS needs the storage server
  (`storage.enabled=false` with `gcs` does not render).
- **Control pods.** The operator points them at `http://ach-agent-storage:8333` with the S3 key the chart
  generates into the Secret `ach-agent-storage-s3`. Helm `lookup` keeps the key across upgrades, so install
  with `helm` or Flux, not through a `helm template` pipeline. An Istio AuthorizationPolicy admits only
  ServiceAccounts named `ach-agent-control*` to port 8333 (the default per-Agent name and the usual profile
  name); an Agent whose profile sets another `control.serviceAccountName` cannot reach it.
- **Existing data.** Objects already in the bucket stay readable. The first start reads the bucket's
  object list, which takes a while for a large bucket.
- **Switching on.** Enable it while no workspace of the namespace is active (no sandbox pods, every
  Workspace asleep). The upgrade rolls the control pods, and a control pod still on the old version saves
  its active workspaces and sessions to the bucket directly on its way out; the storage server may already
  have read the bucket by then and would keep serving the older registry. Writing to the bucket other than
  through the storage server has the same effect at any time.
- **Switching off.** `storage.enabled=false` or removing a namespace from `storage.namespaces` deletes the
  storage server and leaves its volume; nothing uploads what is still on it. First let the Agents of that
  namespace go idle, wait until `ach_agent_storage_unsynced_files` is 0 and the sync container has
  nothing left to send, then change the value.
- **Failures.** While the storage pod restarts, saves retry within `workspace.shutdownTimeoutSeconds` and
  a failed restore is retried by the next message. While S3 is unreachable, saves still succeed but each
  new object waits on S3 (about 30 s when the connection is refused, about 90 s when the endpoint does not
  resolve) and the backlog grows on the volume. A killed pod's last minute or two of changes reach S3
  at its next start, before it takes traffic; every 10 minutes it measures what S3 lacks
  (`ACHAgentStorageSyncLagging`). A file overwritten in place (a `registry.json`) whose change a killed pod
  lost is not uploaded again: S3 keeps its previous version until that state is saved again. Losing the
  volume loses what S3 does not have yet.

### Observability (optional)

Each block under `metrics` is off by default so the chart renders without the Prometheus Operator.

| Value | Renders | Notes |
|-------|---------|-------|
| `metrics.podMonitor.enabled` | PodMonitors `ach-agent-control` and `ach-agent-operator`, and `ach-agent-storage` when the storage server runs | `ach-agent-control` scrapes `:http/metrics` of every Agent control pod in any namespace and sets the `agent` label from the pod label `ach-agent.ackstorm.ai/agent`. `ach-agent-operator` scrapes the operator (`:metrics`), which exports `ach_agent_sandbox_start_seconds` (no `agent` label). `ach-agent-storage` scrapes SeaweedFS (`:metrics`) and the reconcile gauges (`:reconcile`) in `storage.namespaces`. `labels` adds labels to all of them. |
| `metrics.prometheusRule.enabled` | PrometheusRule `ach-agent` | Nine alerts: six on `ach_agent_anomalies_total`, `ach_agent_runs_total` and the exchanged ACH credential (`ACHAgentKeyRefreshFailing`), and three on the storage server (`ACHAgentStorageDown`, which needs kube-state-metrics, `ACHAgentStorageDiskHigh`, `ACHAgentStorageSyncLagging`). `labels` must match the Prometheus `ruleSelector`. |
| `metrics.dashboards.enabled` | One ConfigMap per dashboard (Agents, Agent Detail, FinOps, Start-up) | `labels` must match the Grafana sidecar label (default `grafana_dashboard: "1"`). `annotations` choose the folder, for example `--set-string 'metrics.dashboards.annotations.grafana_folder=100 - Application - ACH Agents'`; the sidecar needs `folderAnnotation=grafana_folder` and `provider.foldersFromFilesStructure=true` to honour it. |

The sidecar must watch the release namespace. The `agent` selector lists the agents with an
`ach_agent_runs_total` series in the time range, which each Agent pod exports from its first scrape. Some panels read other sources and stay empty without them:

- LLM spend and gateway errors: LiteLLM's Prometheus metrics (`litellm_spend_metric_total`,
  `litellm_proxy_*_requests_metric_total`), attributed to an agent through its LiteLLM team
  `ach-env-<environment>`, where `<environment>` is the Agent's `ach.environment`. The engine's own
  estimate (`ach_agent_turn_cost_usd_total`) prices only the models it knows and is shown for comparison.
- Pod CPU, memory and restarts: cAdvisor and kube-state-metrics.
- The Logs row of "ACH — Agent Detail": a Loki datasource with the `namespace`, `pod` and `container` labels.

Each run also logs one `run step` line per model call (duration, time to first token, tokens, the
engine's finish reason) and one `run tool` line per tool call (tool, outcome, duration), keyed by
`invocation_id`. They come from the sandbox, not the Agent pod: in Loki, container `agent` in the
OpenShell namespace, for example `{container="agent"} |= "<invocation_id>"`.

## 6. A standalone Agent

An Agent namespace needs the ambient label, the Secrets the Agent references, one AgentProfile and one
Agent:

```bash
kubectl create namespace demo
kubectl label namespace demo istio.io/dataplane-mode=ambient
kubectl -n demo create secret generic openrouter --from-literal=apiKey=...
```

```yaml
apiVersion: ach-agent.ackstorm.ai/v1alpha1
kind: Agent
metadata: {name: demo, namespace: demo}
spec:
  profileRef: {name: default}
  standalone:
    model:
      name: anthropic/claude-sonnet-4.5
      api: openai
      baseUrl: https://openrouter.ai/api/v1
      headers:
        Authorization: {secretKeyRef: {name: openrouter, key: apiKey}}   # the full "Bearer ..." value
    mcpServers:
      - name: serper
        url: https://mcp.serper.dev/mcp
        headers:
          X-API-KEY: {secretKeyRef: {name: serper, key: apiKey}}
  channels:
    - name: hook
      type: webhook
      source: generic
      routing: {sessionKey: "{{ event.id }}"}
      prompt: "{{ payload | json }}"
      webhook:
        auth: {type: header_token, header: X-Token, secretRef: {name: hook, key: token}}
      delivery:
        url: https://hooks.example.com/result
        headers:
          Authorization: {secretKeyRef: {name: hook-delivery, key: authorization}}
  expose: {service: true}
```

A `webhook` or `queue` channel answers 202 and a `cron` channel answers nothing, so the agent's final answer would
be lost; either can set `delivery`: when a run finishes, the control pod POSTs
`{"invocation_id": "...", "channel": "hook", "state": "completed", "text": "...", "error": null}` to the URL
(`text` is the agent's final text, `null` when there is none; `state` is `completed`, `failed`, `cancelled` or
`skipped`, and `error` is set when the run raised; `invocation_id` equals the `task_id` / `X-ACH-Task-Id` of the 202,
so a receiver can correlate). One attempt per run, 10 s timeout, redirects not followed. A failed POST is logged
and counted in `ach_agent_channel_delivery_failures_total{channel}`. A run that expires in the admission queue
and a run recovered after a control pod restart are not delivered. The control pod needs egress to the URL under the mesh policy (`docs/mesh/`).

`filter.include.tools` limits an MCP server to the tools listed as `<server>.<tool>`. A server with
entries exposes only those tools, a server with none exposes all, and `filter.exclude` wins:

```yaml
spec:
  filter:
    include: {tools: [github.get_pull_request]}
```

`standalone.skills` loads archives of skills when the control pod starts, with header values from Secrets:

```yaml
spec:
  standalone:
    skills:
      - name: toolkit
        type: gitlab
        repo: platform/toolkit
        ref: v1.4.0
        baseUrl: https://gitlab.example.com
        headers:
          PRIVATE-TOKEN: {secretKeyRef: {name: gitlab-skills, key: token}}
```

Each `skills` entry is one `.tar.gz` archive. Every directory in it with a `SKILL.md` is a skill and is
copied whole (references, scripts, subdirectories) to `skills/<directory name>/`; a skill's own directory
is not searched for nested skills. A `SKILL.md` at the root of a `gitlab`, `github` or `bitbucket` archive
installs as `skills/<entry name>/`. Skills load once, when the agent starts, so an entry without `ref`
follows the default branch at the next start. A failed download, an archive with no `SKILL.md` or two
skills with the same name stop the agent. `filter.exclude.skills` drops skills by name. `headers` go only
to the archive host, not to a redirect target on another host.

| `type` | Archive URL built | Usual header |
|---|---|---|
| `url` (default) | `url` as written | any |
| `gitlab` | `<baseUrl or https://gitlab.com>/api/v4/projects/<repo>/repository/archive.tar.gz?sha=<ref>` | `PRIVATE-TOKEN` |
| `github` | `<baseUrl or https://api.github.com>/repos/<repo>/tarball/<ref>` | `Authorization: Bearer ...` |
| `bitbucket` | `https://bitbucket.org/<repo>/get/<ref or HEAD>.tar.gz` (Cloud; use `url` for a server) | `Authorization: Bearer ...` |

The `delivery` and `skills` header values, Secrets included, are sent to whatever URL the entry names, so
use an `https://` URL for any host outside the mesh.

The AgentProfile says how Agents run: the images, the sandbox resources and the runtime fields (`engine`, `limits`,
`workspace`, `artifacts`) at the top of `spec`. The Agent says what it is and may override any runtime field, and the
sandbox `image`, `resources` and `readyTimeoutSeconds`. Blocks merge per field; `workspace.persistence` and the policy
`landlock` and `process` blocks are replaced whole; `env` and network rules merge by name; filesystem lists are
unioned.

```yaml
apiVersion: ach-agent.ackstorm.ai/v1alpha1
kind: AgentProfile
metadata: {name: default, namespace: demo}
spec:
  control:
    image: ghcr.io/ackstorm/ach-agent-control:0.9.6
    terminationGracePeriodSeconds: 60
  sandbox:
    openshell:
      image: ghcr.io/ackstorm/ach-agent-execution:0.9.6
      resources: {cpu: 500m, memory: 1Gi}
      readyTimeoutSeconds: 180
  limits:
    maxActiveWorkspaces: 4
    maxConcurrentInvocations: 4
    maxInvocationSeconds: 300
    maxQueuedTotal: 100
    idempotencyWindowSeconds: 3600
    maxSteps: 50
  engine:
    compaction: {auto: true, keep: {tokens: 8000}, buffer: 20000}
  workspace:
    idleTimeoutSeconds: 600
    shutdownTimeoutSeconds: 30
    maxConcurrentSessions: 1
    persistence: {type: none}
    session:
      idleTimeoutSeconds: 300
  artifacts: {enabled: false, maxArtifactBytes: 1048576, retentionDays: 1}
```

An Agent overrides the sandbox and any runtime field in its own spec:

```yaml
spec:
  profileRef: {name: default}
  sandbox:
    openshell:
      image: ghcr.io/ackstorm/ach-agent-execution-pi:0.8.12
      resources: {memory: 2Gi}
      readyTimeoutSeconds: 300
  limits: {maxSteps: 20}
```

`test/e2e/fixtures/` holds tested examples of a standalone Agent and an ACH Agent.

The operator image checks an Agent against its AgentProfile without a cluster: the rendered runtime
config and the rules the controller reports as conditions (for example the grace period against
`workspace.shutdownTimeoutSeconds`). CRD defaults and CEL rules are not applied; those need
`kubectl apply --dry-run=server`.

```bash
cat profile.yaml agent.yaml | docker run --rm -i ghcr.io/ackstorm/ach-agent-operator:0.9.6 validate -f -
```

### Hooks

A script runs at a fixed moment, addressed `hooks.<moment>.<place>`. `spec.hooks` holds the moments of the
Agent's workspaces and sessions. `channels[].hooks.runStart` runs on each event of one channel. Everything a
hook reads, and everything its result does, is written on the hook: no exit code and no stdout has a meaning
the YAML does not show.

```yaml
spec:
  sandbox:
    forwardEnv: [LOG_LEVEL]               # spec.env literals the sandbox and its hooks get
  hooks:
    workspaceStart: {sandbox: {script: "make deps", timeoutSeconds: 300}}
  channels:
    - name: review
      type: webhook
      source: gitlab
      hooks:
        runStart:
          control:                        # control pod: the Agent's env, Secrets included
            script: |
              git clone "$REPO_URL/$ACH_EVENT_PROJECT_PATH.git" "$ACH_HANDOFF_DIR/repo"
            timeoutSeconds: 300
            files: handoff                # $ACH_HANDOFF_DIR replaces the session's $TMPDIR/handoff/
          sandbox:                        # sandbox, before the prompt is sent
            script: ./checks.sh
            stdout: prompt
            "on": {"0": continue, "78": skip}
```

Write the key `"on"` quoted. Kubernetes' YAML parser and PyYAML read a bare `on` as `true`.

| Field | Where | Values | Meaning |
|---|---|---|---|
| `script` | every hook | string | run as `/bin/sh -eu -c <script>` |
| `timeoutSeconds` | every hook | 1-3600, default 120 | its bound, never past the invocation's deadline |
| `stdin` | `runStart.*` | `none` (default), `prompt` | what the script reads |
| `on` | `runStart.*` | exit code (`"0"`-`"255"`) to `continue`, `answer`, `skip`, `fail`; default `{"0": continue}` | what its result does; a code not listed fails the run |
| `stdout` | `runStart.sandbox` | `log` (default), `prompt` | what `continue` does with stdout |
| `files` | `runStart.control` | `handoff` | what the script leaves in `$ACH_HANDOFF_DIR` replaces the run's session's `$TMPDIR/handoff/` |

**Order for an event.**
1. `runStart.control`.
2. If the run continues to the sandbox: the sandbox is acquired (`workspaceStart` when the workspace
   activates).
3. `sessionRestore`, when the session is not live.
4. The handoff files are installed.
5. `sessionStart`, when the session is new.
6. `runStart.sandbox`.
7. The prompt is sent to the engine.

`runStart` runs once per attempt. A resume after a control restart runs none; a retry of a run lost with its
sandbox runs it again. Every hook can run more than once for one moment (restarts, retries, replays): make it
idempotent, or accept the duplicate.

**Results.**
- `continue`: the run goes on. With `stdout: prompt` the engine gets the rendered prompt, then the hook's
  stdout, then the runtime's own blocks.
- `answer`: the run ends `completed`, with stdout as the reply. An empty stdout fails it.
- `skip`: the run ends `skipped`, with nothing for the caller.
- `fail`: the run ends `failed`, with the stderr tail.
- A timeout, a cancel, a launch error, or stdout over 64 KiB when it is used as prompt or answer fails the
  run, whatever `on` says.

**Lifecycle hooks** take `script` and `timeoutSeconds` only, and pass or fail. A failing `sessionStart` or
`sessionRestore` fails the invocation that needs the session. Any other failing lifecycle hook raises an alarm.

**What a caller sees.**

| Result | A2A | OpenAI | `delivery` |
|---|---|---|---|
| `answer` | `completed`, the reply | the reply | `state: completed`, `text` |
| `skip` | `TASK_STATE_REJECTED`, "The agent did not run for this request." | HTTP 200, `content: ""` (streamed: role chunk, stop chunk, `[DONE]`) | `state: skipped` |
| `fail` | `failed`, the stderr tail | HTTP 500 error body | `state: failed`, `error` |

A turn that ended in `answer` or `skip` leaves no OpenAI session to continue. The next request carries the
whole visible conversation instead. A queue message is acknowledged whatever the result.

An A2A request the agent did not run ends `rejected`: queue full, rate limited, expired in the queue, a routing
error, or a control that is not ready. `failed` means the run started or may have.

**Input and environment.**
- `stdin: prompt` gives the channel's `prompt` template rendered. Without a template it gives the payload's
  text, else the payload as JSON. It never includes the runtime's blocks: memory, A2A instructions, OpenAI
  progress, attachments, the retry notice.
- On an `openai` channel the payload's text holds the visible conversation whenever no session continues.
- Lifecycle hooks and `stdin: none` read an empty stdin.

| Variables | Hooks |
|---|---|
| `ACH_WORKSPACE`; `ACH_WORKSPACE_RESTORED` (`workspaceStart`) | sandbox hooks |
| `ACH_CHANNEL`, `ACH_EVENT_ID`, `ACH_INVOCATION_ID`, `ACH_WORKSPACE_KEY`, `ACH_SESSION_KEY`, `ACH_EVENT_*` | `runStart` |
| `ACH_MCP_URLS`, `ACH_MCP_HEADERS`, `ACH_MODEL_URL`, `ACH_MODEL_HEADERS`, `ACH_MODEL_NAME` | sandbox hooks |
| `ACH_HANDOFF_DIR` | `runStart.control` |

- A `control` hook gets the Agent's declared env: `spec.env` merged over the profile's `control.env`,
  Secrets included. It never gets a runtime-owned name. It runs in its empty `$ACH_HANDOFF_DIR` with a
  throwaway HOME.
- A `sandbox` hook gets the names in `spec.sandbox.forwardEnv` (literals only: naming a Secret is an error)
  the facades, the same as the engine, and `PATH`. It runs with the session's HOME as its working directory
  (`HOME` is not set); workspace hooks run in `/sandbox/ach/workspace`. A hook of a session (`sessionStart`,
  `sessionRestore`, `sessionSuspend`, `runStart.sandbox`) gets the session's scratchpad as `TMPDIR`, as the
  engine does.
- A control hook hands data to the sandbox only through `files: handoff`: it lands in the scratchpad of the
  run's session, `$TMPDIR/handoff/`, replacing the previous run's. Each session has its own, so sessions run
  in parallel; it is never in a snapshot, needs no `persistence.exclude`, and goes when the session closes.
  The agent knows its scratchpad's path from the environment block: the channel prompt names the content,
  as in "`handoff/repo` in your scratchpad is the clone at the event's ref".

**Exit codes.**
- Under `-e` a failing command ends the script with its own code: 1 or 2 for most errors, 126 or 127 for
  a command that cannot run, 128+n for a signal.
- Map to an action only codes your script returns on purpose, and none of those. 78 is the conventional
  "nothing to do".
- Leave 1 unmapped, so an unexpected error fails the run instead of skipping or answering.

**Redaction.**
- stdout and stderr pass through secret and facade-token redaction before they are logged, put in the
  prompt or returned.
- Redaction matches the values as they are. A file in `$ACH_HANDOFF_DIR`, a base64 of a token or any other
  derived value is not redacted.
- Never write a credential into a handoff file or to stdout.

**What the old fields did that this does not.**
- Control scripts of one Agent are not isolated from each other: a clone hook sees every declared Secret.
  Separate Secrets per channel means separate Agents.
- A control script cannot put text into the prompt. Write a file (`files: handoff`) instead.
- A lifecycle hook cannot put text into the prompt. Use a `runStart.sandbox` that reads a marker file in
  HOME.
- `handoff.destination` is gone: the destination is always the session's `$TMPDIR/handoff/`.
- `webhook-script` had its own capacity pool and metrics. Its events are now ordinary runs, under `rateLimit`
  and `retryLostRuns`.
- Rolling back to 0.8.17 loses the saved sessions of Agents with hooks.

#### From 0.8.17

These fields are gone from the CRDs: `channels[].handoff`, `channels[].script`, channel type `webhook-script`,
`spec.hooks.<moment>.script` and `.timeoutSeconds`, `engine.forwardEnv` (on the Agent and its profile) and
`limits.maxConcurrentScripts`. Migrate on 0.8.18 first:
- 0.8.18 refuses an Agent that still sets one: `WorkloadApplied=False`, reason `RemovedFields`, with a message
  naming each field and its replacement. Its running workload stays as it was.
- Upgrade once no Agent shows `RemovedFields` and no AgentProfile sets `limits.maxConcurrentScripts`.

| Before | After |
|---|---|
| `handoff: {destination: handoff, forwardEnv: [TOKEN], script: ..., timeoutSeconds: 300}` | `hooks: {runStart: {control: {script: ..., timeoutSeconds: 300, files: handoff}}}` |
| `type: webhook-script` with `script: {script: ..., forwardEnv: [...]}` | `type: webhook`, `routing.sessionKey: <fixed>` for project events, `hooks: {runStart: {control: {script: ..., "on": {"0": answer}}}}` |
| `spec.hooks.sessionStart` gate: `[ "$ACH_CHANNEL" = tick ] \|\| exit 0`, exit 78 to skip, stdout into the prompt | on channel `tick`: `hooks: {runStart: {sandbox: {script: ..., stdout: prompt, "on": {"0": continue, "78": skip}}}}`, no channel guard |
| `spec.hooks.sessionStart` reading the prompt and answering with exit 78 | on the channel: `hooks: {runStart: {sandbox: {script: ..., stdin: prompt, "on": {"0": answer}}}}`, exit 0, no cut of the runtime's blocks (stdin no longer has them) |
| `spec.hooks.<moment>: {script: ..., timeoutSeconds: N}` | `spec.hooks.<moment>: {sandbox: {script: ..., timeoutSeconds: N}}` |
| `engine.forwardEnv: [NAME]` | `sandbox.forwardEnv: [NAME]` |

A control script now gets every name the Agent declares, not a `forwardEnv` list.

### Engine

`engine.type` (AgentProfile) or `spec.engine.type` (Agent) selects `opencode` (default) or `pi`. The sandbox image
must contain the engine: for `pi`, set `sandbox.openshell.image` to
`ghcr.io/ackstorm/ach-agent-execution-pi:<version>`, which ships PiG as `/opt/pi/pig` (181 MB against
368 MB for `ghcr.io/ackstorm/ach-agent-execution`). `engine.type: pi` on an image without the binary
fails at start with a message naming the engine and the image. pi takes `model.api: openai` only.
`test/e2e/fixtures/pi-profile.yaml` and `pi-agent.yaml` are a tested example.

The known differences between the engines and the security boundaries are in
[local-agent.md](local-agent.md#engines); they apply to Agents in the cluster as well. In the cluster the
boundary is the OpenShell policy, and `denyTools` is not one.

To run upstream pi instead of PiG, use an image with node and the pi package and add `node` to
`runtimeBinaries` (in `operator/internal/openshell/policy.go`); this adds about 215 MB on Alpine. Agents, config and sessions stay as they are.

### OpenAI-compatible channel

A `type: openai` channel answers the OpenAI Chat Completions API, so an OpenAI client uses the
Agent as a model: base URL `https://<host>/openai/<channel>/v1`, API key the Secret's value.

```yaml
channels:
  - name: chat
    type: openai
    openai:
      auth:
        secretRef: {name: chat-api-key, key: token}
```

- `GET /v1/models` lists one model, the Agent's name. The `model` of a request is not checked.
- `POST /v1/chat/completions` with `stream: true` sends the agent's `inform_user` progress as
  `reasoning_content` deltas and a `: keepalive` comment every 15 s, then the whole answer in one
  chunk. Without `stream` the answer arrives when the run ends, so a run longer than a proxy's idle
  timeout (60 s on many load balancers) needs `stream: true`.
- The client sends the whole conversation on every request. When the messages before the last user
  message are an earlier request plus the answer it got, the run continues that session and the
  agent receives only the last message. Otherwise (a new conversation, an edited or regenerated
  message) a new session starts with the visible conversation in its prompt.
- With `persistence: s3` or `volume`, that match is kept in the Agent's S3 store for the session
  retention, so a conversation continues after the sandbox and the control restart. With
  `persistence: none` it is kept in the control's memory, and a conversation continues only while
  its session is alive in its sandbox. The session ends with its idle timeout
  (`workspace.session.idleTimeoutSeconds`, 60 s by default), an eviction by
  `maxConcurrentSessions`, the sandbox going away, or a control restart;
  the next message then replays the conversation.
- `tools`, `temperature`, `max_tokens`, `n` and the other sampling fields are ignored: the agent
  runs with its own model settings and tools.
- `file` parts (`file_data`) and `image_url` parts with a base64 `data:` URI become Workspace
  artifacts the agent reads with `read_artifact`. They need `artifacts.enabled` on the
  AgentProfile and `read_artifact` not excluded; each file is bound by `artifacts.maxArtifactBytes`,
  a request by 32 MiB. `file_id` and `https://` image URLs are rejected.
- `routing.sessionKey` is not allowed. `routing.workspaceKey: session` gives every conversation its
  own sandbox.

### Waiting for a long job

An agent that polls a job with `sleep` in the shell makes a model call per poll, carries every poll in its
context and holds an invocation slot for the whole wait; `maxInvocationSeconds` and `maxSteps` bound it.
With opencode, `engine.denyTools: [shell]` takes the shell away. Two patterns end the run instead and
start a new one when the job is done.

The job calls back. When the job can POST on completion, give the agent a generic webhook channel whose
session comes from the payload, and have the agent pass the job that URL and its session key when it
starts the job:

```yaml
channels:
  - name: job-done
    type: webhook
    source: generic
    routing: {sessionKey: "{{ payload.session }}"}
    prompt: "The job finished: {{ payload | json }}"
    webhook:
      auth: {type: header_token, header: X-Token, secretRef: {name: job-done, key: token}}
```

The callback continues the session that started the job only if both runs use the same workspace and
session key (`routing.workspaceKey` and `routing.sessionKey` on both channels), and only while the
session is open (`workspace.session.idleTimeoutSeconds`) or, with `persistence: s3` or `volume`, saved.

A cron tick checks. A `cron` channel with a `hooks.runStart.sandbox` script checks the job before the model is
called. With `stdout: prompt` and `"on": {"0": continue, "78": skip}`:
- Exit 78 skips the tick with no model call.
- Exit 0 runs the agent with the script's stdout after the prompt.
- Any other exit fails the tick.

The hook belongs to the channel, so the other channels never run it. It runs in the sandbox with no Secret
(`spec.sandbox.forwardEnv` takes literal values only), so it fits a status the job publishes without a
credential. It reaches the job's host only through a network rule in `spec.sandbox.openshell.policy`. With
`delivery` on the cron channel, a skipped tick is POSTed with `state: skipped`.

```yaml
channels:
  - name: job-check
    type: cron
    cron: {schedule: "*/2 * * * *"}
    prompt: "Write the report for the finished job."
    hooks:
      runStart:
        sandbox:
          stdout: prompt
          "on": {"0": continue, "78": skip}
          script: |
            status=$(wget -qO- https://jobs.example.com/v1/latest)
            echo "$status" | grep -q '"state": *"done"' || exit 78
            echo "$status"
```

## 7. An ACH Agent

With `capabilityServer: ach` the Agent takes its model, MCP servers and context from an ACH Environment,
with a credential for one identity in that Environment from exactly one of:

- `keyFrom.tokenExchange` (ACH 1.1.0 or later). The control pod exchanges a projected token of its control
  ServiceAccount (the profile's `control.serviceAccountName`, else `ach-agent-control-<uid>`) at ACH for a
  short-lived credential, which it renews at 80% of its lifetime. No key is stored in the cluster.
  `environment` is required and `baseUrl` must be `https://` and equal ACH's `ACH_BASE_URL` (a trailing
  slash is ignored): it is the token's audience.
- `keyFrom.secretKeyRef`: a static `ek_` in a Secret, for an ACH outside this cluster or a manual key.

```yaml
apiVersion: ach-agent.ackstorm.ai/v1alpha1
kind: Agent
metadata: {name: k8s-doctor, namespace: ach-agent}
spec:
  profileRef: {name: default}          # control.serviceAccountName: ach-agent-control
  capabilityServer: ach
  ach:
    baseUrl: https://api.example.com
    environment: agent-k8s-doctor
    keyFrom:
      tokenExchange: {identity: ai.run@example.com}
    model:
      name: ackstorm.smart
      api: openai
      limits: {context: 524288, output: 65536}   # optional; overrides the limits ACH reports
  channels:
    - name: tick
      type: cron
      cron: {schedule: "*/15 * * * *"}
```

`ach.mcpServers` (same shape as `standalone.mcpServers`) adds MCP servers the Environment does not have.
They authenticate with their own headers and are never sent the ACH credential; a name the Environment
already serves fails the control pod's start.

ACH issues the credential only when a platform admin's `KeyGrant` names the identity, the Environment and
the requester `<namespace>/<control ServiceAccount>`, for example `ach-agent/ach-agent-control` (see the ACH
documentation). Without one the control pod fails to start and logs ACH's code, for example
`ACH token exchange refused: not_granted`.

Trust boundary: any pod that runs as a namespace's control ServiceAccount can exchange every grant that
names `<namespace>/<serviceaccount>`, so the granularity of a grant is the namespace and ServiceAccount, not
the Agent. Agents sharing a profile ServiceAccount can use each other's grants. Keep Agents in a namespace
where only Flux and the ach-agent operator create pods, StatefulSets and Agents, and give Agents that must
not share grants different namespaces or profile ServiceAccounts. ACH reviews the token with a TokenReview,
whose request body contains it: keep `tokenreviews` at audit level `Metadata`.

The control pod exports `ach_agent_key_expiry_timestamp_seconds`, `ach_agent_key_lifetime_seconds` and
`ach_agent_key_refresh_failures_total`; `ACHAgentKeyRefreshFailing` fires when less than 10% of the
credential's lifetime is left.

## 8. Reply latency

A message pays one of three costs, depending on what is still running for its Workspace:

| State | Cost (EKS, measured) |
|---|---|
| opencode running | ~1.3s, the model call |
| sandbox up, opencode stopped | ~8s at most: S3 restore of the session HOME (skipped when the sandbox kept it), opencode boot, MCP connect |
| no sandbox | ~22s: Sandbox CR, scheduling, OpenShell's `/sandbox` PVC (~12s on EBS), containers, opencode boot |

Two timers decide the state, in order. `workspace.session.idleTimeoutSeconds` after its last turn a
session's opencode is stopped and its HOME saved. With `persistence: s3` and a session timeout
above `0` the HOME stays in the sandbox, so the next message of that conversation resumes it in place
instead of restoring it from S3; with a `0` timeout it is deleted. Only once no session of the
Workspace is running does `workspace.idleTimeoutSeconds` start; when it runs out the Workspace
is committed and the sandbox deleted. `0` acts on the next lifecycle tick (about a second); a
run that a `runStart` hook ends counts as the end of its work.
`workspace.idleTimeoutSeconds: -1` never deletes the sandbox for idleness.

`workspace.idleTimeoutSeconds` is per Agent. `workspace.session.idleTimeoutSeconds`, when set, also
applies to every channel; unset, a session takes the default of the channel it last ran on: `0` for
`cron`, whose sessions never get a follow-up, and `60` for `a2a`, `openai`, `webhook` and
`queue`. An Agent with a cron and a chat channel and `workspace.idleTimeoutSeconds: 0` then deletes
the sandbox right after a tick, and a minute after the last chat message.

A run can be lost with its sandbox, or broken by a control restart or upgrade. ACH recovers it once
on every channel that runs an agent. A lost sandbox gets a retry: the same invocation starts again on
the replacement sandbox, within its original deadline, with a notice that the first attempt may have
acted. Across a control restart or upgrade, the engine usually re-issues the interrupted model call
itself and the run completes. The control sends a resume only when the run ends failed across the
restart: one message into the same session, with its own deadline, and its result goes out under
the original invocation id. The resume also follows an engine failure in that window that the
restart did not cause, for example a pi step-limit abort, which then gets a fresh step budget. A
deadline, a stall, a cancellation or a failure the agent reports is not recovered. Neither is a run whose engine process dies
mid-turn: it ends `failed` with "settlement lost", not settled by the engine. The first attempt
may already have caused side effects, so they can repeat once. `retryLostRuns: false` on a channel
turns recovery off. It does not stop the engine's own re-issue of an interrupted call.

```yaml
    - name: tick
      type: cron
      cron: {schedule: "*/15 * * * *"}
      retryLostRuns: false   # a repeated tick would repeat its side effects
```

Recovery has limits:

- A run adopted after a control restart, resumed or not, gets no retry and no `delivery` if its sandbox is then lost.
- If the sandbox and the control are lost together after the run started, nothing recovers it. Only a queue source redelivers.
- With `openai`, the caller has gone after a control restart, so a resume's answer reaches no caller; the session keeps it.
- With A2A on `persistence: none` or `volume`, `tasks/get` cannot return a resume's result after a restart.
- A resume gets its own `maxInvocationSeconds`, so one event can run for up to twice that.
- If the control starts stopping while it reads an engine-failed run after a restart, that run is delivered as failed and not resumed.
- A resume that is not replayed from the journal queues behind events admitted after the restart.
- Runs on a unit started by a release without lost-run recovery are not resumed: the unit does not report the routing keys.
- A custom execution image of an earlier release rejects a retry or resume start. That recovery fails: for a resume the original outcome stands, for a retry the run ends failed.
- The runs a unit of an earlier release finished before the upgrade count as delivered. They are not delivered again or resumed.
- A unit of an earlier release keeps its Workspace's new events until it is idle, then it is retired. A Workspace with steady traffic keeps its old-release unit until it goes idle.

An `a2a` channel keeps one session per `contextId` in one Workspace per channel, so a caller starts a fresh
session by sending a new `contextId`. For a fresh session per task with the same files, set
`routing.sessionKey: "{{ event.a2a.taskId }}"`.

`routing.workspaceKey` decides how often a message lands on a new sandbox. `session` gives every
conversation its own sandbox, so every new conversation pays the full cold start. For a chat
channel, a per-user key (`"{{ event.headers.x-litellm-user-id }}"`) sends a user's new conversations
to their running sandbox; set `workspace.maxConcurrentSessions` to the channel concurrency. A user's
conversations then share `/sandbox/ach/workspace`, and a channel with `files: handoff` needs `workspaceKey: session`.
`maxConcurrentSessions` counts live sessions, idle ones whose engine is still up included, so the
profile's memory must fit that many engines (opencode takes about 200 MiB each). At the limit a new
conversation closes the longest-idle one as its idle timeout would: with `persistence: s3` or `volume`
it resumes on its next message, with `none` it starts over.

The trade-off is pods held against restore cost: each active Workspace keeps one sandbox (the
profile's resources) for the session timeout plus `idleTimeoutSeconds` after its last message.
A long session timeout with a short Workspace timeout keeps opencode alive for as long as the
sandbox exists.

`workspace.persistence` decides what survives the sandbox, for the Workspace files and the session
HOMEs together. With `type: none` (the default) both are lost when the sandbox is deleted. With
`type: s3` both are saved to the install-wide S3 store (`runtime.storage`) when they go idle and
restored on the next sandbox; `retentionDays` is required, and `session.retentionDays` (optional, at
most `retentionDays`) keeps saved sessions for less. An Agent's `persistence` block replaces the
profile's as a whole.

```yaml
workspace:
  persistence: {type: s3, retentionDays: 90}
  session: {idleTimeoutSeconds: 300, retentionDays: 7}
```

With `type: s3`, `exclude` leaves Workspace paths out of its snapshot; the session HOMEs are saved
as before. Each entry is a pattern relative to the Workspace (`*`, `?`, `[...]`, `**`, as Python's
`PurePath.full_match`): a path that matches goes, and a matched folder goes whole. `handoff`
matches `handoff/` but not `handoff2/`; `**/*.log` matches log files at any depth; `*` leaves out
the whole Workspace and keeps only the sessions. An excluded path does not exist after a restore,
so whatever creates it (a `runStart` hook with `files: handoff`, for one) must do so on every run.
At most 50 patterns, no leading `/`, `.` or `..`; any other type rejects the field.

```yaml
workspace:
  persistence:
    type: s3
    retentionDays: 30
    exclude: [handoff]   # the MR clone the runStart hook makes again on every event
  session: {retentionDays: 14}
```

The runtime keeps its data under `/sandbox/ach`: the Workspace in `/sandbox/ach/workspace`, the
session HOMEs in `/sandbox/ach/sessions`. With `none` and `s3`, `/sandbox` is an emptyDir deleted with the
sandbox (`workspace_volume: empty_dir` in the gateway values above; without it OpenShell creates a PVC per
sandbox, which only adds start-up time). The emptyDir counts against the profile's
`sandbox.openshell.resources.ephemeralStorage` together with the scratchpad: with `ephemeralStorage: 2Gi`, the
Workspace, the session HOMEs and the scratchpad share 2Gi, and past it Kubernetes evicts the sandbox and what
was not in a snapshot is lost. With `volume`, the Workspace PVC is mounted at `/sandbox/ach` instead.

#### The scratchpad

Each session also gets a scratchpad: `/tmp/ach/scratch/<session>`, in the sandbox container's own
filesystem, outside `/sandbox`, its HOME and the Workspace, given to the engine and every tool it runs
as `$TMPDIR`. It is never in a Workspace or session snapshot and never on a volume, under any
persistence type: it is emptied when its session closes and goes with the sandbox. It counts against
the profile's `sandbox.openshell.resources.ephemeralStorage`, so size that for the agent's drafts:
past it, Kubernetes evicts the sandbox. Every agent is told about it (below); an agent's own prompt only
names what it keeps there, such as "deck workspaces go in `$TMPDIR/presentations/`".

#### What every agent is told

The runtime appends one block to every agent's system prompt, after its own prompt and the Environment's
instructions, whatever `prompt.compose` says, on both engines:

```
# Environment

- Workspace: `/sandbox/ach/workspace`, your working directory. It is saved between conversations: keep in
  it only what must last, and never leave temporary files there.
- Scratchpad: `/tmp/ach/scratch/<session>` (`$TMPDIR`). Nothing in it is saved, and it is deleted when this
  conversation ends. Drafts, renders, downloads and one-off scripts go there, never in the Workspace.
- Each message starts with the current time (Europe/Madrid).
```

With `persistence.type: none` the Workspace line says instead: "It is not saved: it is deleted when the
Workspace goes idle." `persistence.exclude` is not mentioned: what the agent writes there is the operator's
concern, not the agent's.

Each run's message starts with `Current time: Sat 2026-12-05 09:41 CET (Europe/Madrid)`, in `timezone`
(an IANA zone): set it on the AgentProfile for all its Agents, and on an Agent to override it; unset on both
is `UTC`. The system prompt carries no time, so it stays cacheable for the whole conversation. An unknown
zone fails the render. Set `timezone` only on a profile whose images are 0.8.23 or later, and on an Agent
whose profile is: an older control rejects the field.

#### Workspace volumes (`type: volume`)

With `type: volume` each Workspace gets its own PVC, created by the operator in the sandbox namespace
(`openshell`) as `ach-ws-<hash>` and mounted at `/sandbox/ach` by every sandbox of that Workspace.
The Workspace files and the session HOMEs stay on it: an idle session stops opencode and keeps its
HOME, an idle Workspace deletes the sandbox and keeps the PVC, and the next event mounts the PVC in a
new sandbox and resumes the conversation. Nothing is transferred and no S3 store is needed.

```yaml
workspace:
  persistence:
    type: volume
    retentionDays: 30               # a PVC with no sandbox for this long is deleted
    volume:
      size: 10Gi                    # applies to new Workspaces
      storageClassName: gp3-delete  # optional, the cluster default class; applies to new Workspaces
      accessMode: ReadWriteOnce     # default; or ReadWriteMany
  session: {idleTimeoutSeconds: 300, retentionDays: 7}  # HOMEs unused this long go at Workspace start
```

Requirements:

- Gateway mTLS (`openshell.tls.secret`, above). Without it the operator refuses the Agent
  (`WorkloadApplied=False`, reason `VolumeRequiresGatewayTLS`).
- `server.drivers.kubernetes.allowDriverConfig: true` in the OpenShell values, only with gateway mTLS
  on. The switch lets every caller allowed to create sandboxes set driver config (node selectors,
  tolerations, resources, labelled PVC mounts); with mTLS the operator is the only such caller, and it
  sends nothing but the Workspace PVC mount. Turning the switch off again fails every sandbox created
  with driver config until it is recreated.
- Only the operator may create PVCs in `openshell`: the gateway mounts any PVC there that carries
  `openshell.ai/sandbox-attachable: "true"` and `openshell.ai/sandbox-attachable-workspace: <workspace>`.
- A StorageClass with `reclaimPolicy: Delete`. Deleting the Agent deletes its PVCs, and then the class
  deletes the volumes; with `Retain` the PVs stay behind.
- Write access for uid/gid 10001, the sandbox user. Block volumes (EBS gp3) get it through the pod's
  `fsGroup`; NFS (EFS) ignores `fsGroup`, so its access points need `uid`/`gid` 10001. `local-path`
  pins the PV to one node and suits single-node clusters only.

A Workspace's new sandbox starts once the old pod is gone, with either access mode. `ReadWriteOnce`
(gp3) stays in one AZ and takes about 10 s to attach; `ReadWriteMany` (EFS) spans AZs and survives
node loss. Example classes on EKS:

```yaml
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata: {name: gp3-delete}
provisioner: ebs.csi.aws.com
parameters: {type: gp3}
reclaimPolicy: Delete
allowVolumeExpansion: true
volumeBindingMode: WaitForFirstConsumer
---
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata: {name: efs-delete}
provisioner: efs.csi.aws.com
parameters:
  provisioningMode: efs-ap
  fileSystemId: <file system id>
  directoryPerms: "700"
  uid: "10001"
  gid: "10001"
reclaimPolicy: Delete
```

Changing `size`, `storageClassName` or `accessMode` applies to new Workspaces; existing PVCs keep
theirs. Changing `type` on a live Agent starts every Workspace fresh: after a change away from
`volume` each PVC is deleted once its sandbox is gone.

### Accepted events and restarts

The control keeps every event it acknowledged in agent storage until the event's run reaches a sandbox or a
`runStart.control` hook ends it. It records the result of a run a control hook ended by invocation id for
`limits.idempotencyWindowSeconds`, so a replayed event returns that result without running the hook again;
a crash before the record runs the hook again. After a restart the next control runs what is left, once,
before it accepts new events. Channels `webhook`, `cron`, `queue` and `a2a`, and a resume, are kept. `openai`
is not: its caller holds the connection and retries when it drops.

- It needs the operator's storage bucket. With none, an event still queued when the control stops is lost.
- An entry older than `limits.maxInvocationSeconds` is dropped.
- A replayed event runs outside the channel's rate limits.
- An `openai` or A2A caller has gone after a restart, so a replayed answer reaches only the session. With A2A on `persistence: s3`, `tasks/get` returns it too.
- An A2A request still queued when the control stops stays `working` and runs after the restart. Without storage it ends `rejected` and is sent again.
- If the control stops between a run's start and the removal of its entry, the event is matched to the adopted run or, when its sandbox is gone too, run again.
- A stopping control does not replace a lost sandbox. The next control does when work needs it.
- Replay waits for adopted units only when an entry still needs matching. An empty journal never delays readiness.

A `cron` channel records each tick it fires. At boot it runs the latest tick it missed.
It runs one tick, never a backlog, and none while no tick has been recorded for that channel or without storage.

An event sent while no control is ready (a restart takes about 15 s) gets 503 from the route. The mesh does not
retry it, so a sender that does not retry, such as a GitLab webhook, loses it.
