# ach-agent

## Layout
- `operator/` Go module: Agent/AgentProfile CRDs, controller, render, OpenShell backend; HermesAgent CRD (`docs/hermes-agent.md`).
- `runtime/` Python package `ach_runtime` (control and execution roles), distribution `ach-agent-runtime`. Two engines, `engine.type` `opencode` (default, `execution` image) and `pi` (PiG at `/opt/pi/pig`, `execution-pi` image); they differ as `docs/local-agent.md#engines` lists.
- `runtime/bin/ach-agent` + `ach-runtime run`: local agent from an Agent CR (`spec.dev`) in the current directory, engine TUI attached (`docs/local-agent.md`).
- `chart/` Helm chart (operator, CRDs, RBAC, Secret admission policy, a SeaweedFS storage server per Agent namespace with its scripts in `chart/files/storage/`); `make chart-test`, `make storage-smoke` (docker).
- `test/e2e/` kind cluster `ach-agent-e2e` (Istio ambient + cert-manager + OpenShell with gateway mTLS + stub upstreams) and the Go e2e suite; `make e2e-up|e2e-run|e2e-down`. Every kubectl/helm call uses `--context kind-ach-agent-e2e`; never touch the shared `ach-e2e`. The exchange stub (8093, HTTPS) uses a CA generated into the gitignored `test/e2e/.tls/`; the e2e control image trusts it via `SSL_CERT_FILE`.
- `skills/ach-agent-builder/`: the skill users hydrate (ACH Environment `extras-agent-builder`) to build an agent: a short generic `SKILL.md`, detail in `references/<topic>.md`. Public: no internal hosts, names or clients.
- `docs/install.md`, `docs/mesh/` install guide, reference mesh policy and gateway PKI (`openshell-pki.yaml`).
- `docs/superpowers/` and `docs/plans/`: specs and plans, both gitignored (`git add -f` only when asked).
- Release: `make release-bump VERSION=X.Y.Z`, then a `chore(release): vX.Y.Z` commit on `main` (see `.github/workflows/release.yml`); `make release-check` verifies runtime, chart and CHANGELOG agree.

## Invariants
- The runtime never calls the Kubernetes API or the OpenShell gateway API.
- Use `/usr/bin/git` for every git command.
- A change to how an agent is built or run (a flag, a manifest field, a channel, a page) updates `skills/ach-agent-builder` in the same PR: the right `references/<topic>.md`, and `SKILL.md` only when a phase or rule changes.

## Runtime tests (from `runtime/`)
```bash
# as CI runs it: starts the S3 fixture and runs in the devtools image (opencode inside)
make -C runtime test-unit                                      # full suite
make -C runtime test-unit TESTS=tests/harness/test_hosted.py   # a file, a folder or a node id
```
