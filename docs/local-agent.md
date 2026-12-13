# Local agent

`ach-agent run` runs an Agent CR (`kind: Agent`, with an optional `spec.dev` block) on your machine: the same harness, engine and
capability (an ACH environment, or a standalone model and MCP servers) as the cluster, in one container,
with no Kubernetes and no S3. The directory you launch
it from is the agent's workspace, and the engine's TUI opens on its session.

## Install

The host needs Docker and, optionally, `ach-cli`. Copy the script onto your `PATH`:

```bash
install -m 0755 runtime/bin/ach-agent ~/.local/bin/ach-agent
```

It runs `ghcr.io/ackstorm/ach-agent-local:latest`; set `ACH_AGENT_IMAGE` to use another image.

An agent that needs tools the image lacks (Node, a browser) keeps a `Dockerfile` beside the Agent CR.
`ach-agent run` builds it before every run, Docker's cache making an unchanged build take about a second,
and runs the result. The Dockerfile must start from the runtime image it is given:

```dockerfile
ARG ACH_AGENT_IMAGE=ghcr.io/ackstorm/ach-agent-execution:<version>   # the default is the production base
FROM ${ACH_AGENT_IMAGE}
```

## Authoring flow

1. Hydrate in the agent's folder the ACH Environments that hold the MCPs, skills, plugins and
   instructions the agent needs (`ach-cli environment hydrate <env>`), and list them in
   `dev.ach.environments`; the agent's own Environment is created only when it is deployed. From a plugin the agent gets only its skills, named `<plugin>-<skill>` as
   `ach-cli hydrate` names them for opencode and pi; a plugin's MCP servers must be in the environment
   too, and a native-delivery plugin is skipped. The environment's instructions follow the agent's
   prompt, sorted by name; `filter.exclude.instructions` drops one by name.
2. Sign in: `ach-cli login`. An `ek-` key in `ACH_KEY` (see Credentials) works only with a single Environment.
3. `ach-agent init` writes `agent.yaml`, an Agent CR, and its prompt (`AGENTS.md`).
4. `cd` into the directory the agent works on, then run `ach-agent run --tui --config <path>/agent.yaml`. Without
   `--config` it reads `./agent.yaml`, which makes the agent's own directory its workspace.
5. Iterate: edit the Agent CR or prompt, quit the TUI, run again.

The skill [`ach-agent-builder`](../skills/ach-agent-builder/SKILL.md) walks an agent (or a person) through these
steps, from a folder that already works in a session to the agent's own repository.

The harness hydrates the environment at boot and warms the session with one turn before the TUI opens,
so a bad environment, model or credential fails before you type anything.

Quit the TUI with `ctrl+c` twice, or `/exit`. That stops the agent and removes the container
(`ach-agent: stopped`). The resume hint opencode prints on exit does not apply here: the session lived in the
removed container, so the next `ach-agent run` starts a new one.

## One request

`ach-agent run --event "<request>"` (or `--event @request.txt`) sends one request in place of the warm-up turn,
prints the agent's final reply on stdout and exits. It exits 0 when the run completes. It exits 1 when the run fails or the agent cannot start
(the error and the log tail go to stderr), and 2 on a usage error. No TUI opens and no TTY is needed. The
request reaches the agent as a webhook message, not through an A2A channel. `limits` apply.

With `--channel <name>`, the event is that channel's body: a JSON object for a webhook or queue channel
(`ach-agent run --event @body.json --channel webhook`), `{}` for a cron one, which ignores it. It goes
through the channel's routing and prompt as the real sender's would, and a body the routing cannot read
fails before the agent starts, with the reason. The webhook's auth is not checked. An a2a or openai
channel takes plain `--event`.

The run ends with one line on stderr: steps, tool calls by server, seconds and cost, as in
`ach-agent: run: 44 steps, 53 tool calls (mcp-zoho-desk-ro 32, mcp-gitlab-ro 17, mcp-slack 1), 229 s, $0.31`.

## The Agent CR

`ach-agent init` writes a first Agent CR to `./agent.yaml` (`--config <path>` picks another) and stops if the
file exists, and writes a one-line `AGENTS.md` beside it when there is none. It runs no image. Replace every
`CHANGE_ME` (`ach.environment`, the token-exchange `identity`, `dev.ach.environments`) and the rest with your agent:

```yaml
apiVersion: ach-agent.ackstorm.ai/v1alpha1
kind: Agent
metadata: {name: ticket-classifier}
spec:
  profileRef: {name: default}
  capabilityServer: ach
  ach:
    baseUrl: https://hub.example.com
    environment: CHANGE_ME
    keyFrom: {tokenExchange: {identity: CHANGE_ME}}
    model: {name: CHANGE_ME, api: openai}
  prompt:
    system: {type: ach, ach: agent-ticket-classifier}
  channels:
    - name: webhook
      type: webhook
      source: generic
      routing: {workspaceKey: "ticket:{{ payload.ticket_id }}", sessionKey: "ticket:{{ payload.ticket_id }}"}
      prompt: "Review this: {{ payload | json }}"
      webhook:
        auth: {type: header_token, header: x-webhook-token, secretRef: {name: classifier-webhook, key: secret}}

  dev:
    ach:
      profile: default                   # ach-cli profile: my identity and Hub URL
      environments: [CHANGE_ME]          # the Environments this folder hydrated (ls .ach/), one granting the model
    prompt:
      system: {type: file, file: ./AGENTS.md}
```

This is the Agent CR the cluster runs; `ach-agent run` reads it as it is and is always a dev run. `run` needs one of
`--tui`, `--ui` and `--event <text|@file>`. The launcher renders it with the operator image
(`ghcr.io/ackstorm/ach-agent-operator:latest`, `ACH_AGENT_OPERATOR_IMAGE` overrides it), which checks the whole
Agent and then starts the runtime image as above. An Agent CR with no `dev` block runs.

`spec.dev` is read only by a dev run, never holds a secret, and restarts nothing in the cluster:

| Key | In a dev run |
|---|---|
| `dev.ach.profile` | The ach-cli profile whose URL and credential replace `ach.baseUrl` and `ach.keyFrom`. Unset: ach-cli's default profile, with a warning. |
| `dev.ach.environments` | The Environments the run hydrates together, as a folder that hydrated them does: their models, MCP servers, skills, plugins and instructions merge (the first one wins on a name both have), and the first replaces `ach.environment`. One of them must grant the model (`ach-cli environment describe <env>` lists it). Several need a signed-in profile (`ach-cli login`): an `ek-` key is bound to one Environment. |
| `dev.ach.model` | Replaces `ach.model` whole. |
| `dev.standalone.model` | Replaces `standalone.model` whole. |
| `dev.prompt.system` | Replaces `prompt.system`: `type: file` only, the path relative to the Agent CR file. |
| `dev.skills[]` (`name`, `path`) | Adds skill folders; one replaces a skill of the same name. |

A Secret is read from the shell: key `K` of Secret `S` is the variable `<S>_<K>`, upper case, anything outside
`A-Z0-9` turned into `_`. `classifier-webhook` / `secret` is `CLASSIFIER_WEBHOOK_SECRET`. `run` stops and lists
the variables that are unset.

A dev run prints two warnings:

- `WARN profile not loaded; local defaults used`: `profileRef` is not read; the built-in local defaults apply.
- `WARN memory not loaded in a dev run`: `memory` is off.

Workspace persistence and artifacts are off, there is one workspace and one session, `sandbox` and `expose` are
not applied, and the engine is opencode only. Check the Agent CR against the cluster with
`kubectl apply --dry-run=server -f agent.yaml` before deploying.

### Channels, ports and the page

With `--tui` or `--ui` the Agent's channels are loaded into the one session. The runtime listens like the
deployed control: channels on `127.0.0.1:8080` (`--port N` moves it) at their real paths
(`/channels/<name>/events`, `/a2a/<name>/`, `/openai/<name>/v1/...`), with their real auth, routing and prompt
template, and dev calls on `127.0.0.1:8090` (`--dev-port N`):

| Call | What it does |
|---|---|
| `POST /cron/<name>` | Runs the cron channel now, with the time of the call as its tick. |
| `POST /queue/<name>` | Submits the JSON object body as a message of the queue channel. |
| `GET /runs`, `GET /runs/<id>` | Every accepted run, newest first: channel, rendered keys, state, reply, delivery. |
| `GET /channels` | The channels, their auth header and scheme and, only for a secret this run generated, its value. |
| `POST /ingress/<path>` | Forwards to the channels port, so the page needs no CORS. |
| `GET /runs/<id>/trace` | The run's own records: start, each model call (tokens, cost, time to first token), each tool call, completion, anomalies. |
| `GET /logs?after=<n>` | The log lines after line `n` (the last 2000 are kept), as the log file has them. |
| `GET /metrics` | The Prometheus counters the control serves. |

`--ui` also serves a page at `http://127.0.0.1:8090/`: a form per channel (webhook headers and JSON body with a
fresh `idempotency-key` per send, an A2A or OpenAI chat box, "run now" for cron, JSON for queue) and the runs,
refreshed every 2 s. An `hmac` webhook is signed by the page (HMAC-SHA256 of the body in `x-hub-signature-256`). `POST /cron`, `/queue` and `/ingress` answer 415 unless the content type is `application/json`. `--ui` alone starts no TUI and no warm-up turn and runs until Ctrl-C; `--ui --tui` does both.

The page's Observability tab shows totals for the dev run (runs, median run time, tokens, share of input read
from the cache, cost), a timeline per run (queued + start, model calls with their first token, tool calls) with the
run's log lines, a live tail of the log and the counters. All of it is in memory and goes with the run.

A secret for inbound auth (webhook `secretRef`, A2A and OpenAI bearer) or for a delivery header that is unset in
your shell gets a random value for the run; `run` prints it. A value you set is never shown by `GET /channels`:
type it in the page.

| Rule | In a dev run |
|---|---|
| cron | The schedule does not tick; fire it by hand. |
| queue | No consumer starts; submit a message by hand. |
| delivery | Shown on the run, never sent. |
| routing | Rendered and shown on the run, not used. |
| session | Every event, whatever its channel, runs in turn in the TUI's one session. |

## Skills, tools and limits

A skill you are still writing is a folder: `dev.skills` takes `{name, path}` entries, `path` relative to the
Agent CR file. The folder must hold a `SKILL.md`; it is copied to `skills/<name>/` at the start of every run, so
an edit shows at the next `ach-agent run`, and it replaces a skill of the same name from the environment. Every
engine loads it the same way. `dev.skills` takes only `name` and `path`, and never reaches the cluster.

A model served on your machine (Ollama, vLLM, LM Studio) is reachable from the container as
`host.docker.internal`, e.g. `baseUrl: "http://host.docker.internal:11434/v1"` in `dev.standalone.model`.

`spec.engine.denyTools` hides native engine tools from the model. With opencode a name is a permission action:
`read`, `edit`, `glob`, `grep`, `shell`, `webfetch`, `websearch`, `question`, `skill`, `browser`
(`opencode debug agents` prints the ones in use). The shell is `shell`: `bash` matches nothing there, and
opencode names are not checked. Subagents are always denied with opencode, and pi has none. With pi the names are `read`, `bash`, `edit`, `write`, `grep`, `find`, `ls`,
`codemode`, `tool_search`; a name that is not a pi tool is an error at start. It is not a
boundary: `bash` reaches what a denied tool would. With opencode, `execute` (Code Mode) is always denied, so
MCP tools are called directly.

Compaction and timeouts are internal defaults of `run`. `limits.maxSteps` caps the engine steps of one turn: at
the cap opencode disables tools and the turn ends without a reply (pi: see Engines), so a long task needs a
higher value, e.g. `spec.limits: {maxSteps: 400, maxInvocationSeconds: 3600}`.

A channel's `runStart` hook runs on that channel's events in a dev run, and on nothing typed in the TUI.

## Engines

In the cluster `engine.type` is `opencode` (default) or `pi`; `ach-agent run` is opencode only. pi is PiG, a Go build of the pi coding
agent, shipped as `/opt/pi/pig` in the `ghcr.io/ackstorm/ach-agent-execution-pi:<version>` image (181 MB
against 368 MB for `execution`).

| Topic | opencode | pi |
|---|---|---|
| `limits.maxSteps` | Native, exact | Soft, can overshoot by a turn or two, ends `failed` with no final answer |
| File tools outside the workspace | Denied by `external_directory` | Allowed, bounded only by the boundary below |
| `model.api` | openai, gemini, anthropic | openai only; others fail at start with a config error |
| Reasoning tokens in usage | Reported | Null |

`limits.maxSteps` and `maxInvocationSeconds` apply to the warm-up turn only; in the TUI a person is at the
keyboard.

A crash during a tool leaves the tool's effect done once, and the next prompt carries a "No result
provided" tool result for it. The harness does not retry, so a model that reads that result may redo the
action.

## Security

| Mode | Boundary |
|---|---|
| Agent in OpenShell | The OpenShell policy |
| `ach-agent run` | The Docker container: `--user` of the caller, only `$PWD` and `/agent` (read-only) mounted, unrestricted network |
| `engine.denyTools` | Not a boundary: `bash` reaches what a denied tool would |

pi loads no extensions beyond its built-in MCP client, and MCP traffic goes through the harness facades.

## Credentials

With `capabilityServer: ach`:

- `ACH_URL` and `ACH_KEY` both set in the environment (CI): used as they are, ach-cli is not called.
- Otherwise the script reads `dev.ach.profile` from the Agent CR and takes the Hub URL from
  `ach-cli profile show <profile>` and the credential from `ach-cli token --profile <profile>`.

A standalone Agent CR needs neither ach-cli nor `ACH_*`. In both modes every Secret variable it reads must be
set in your shell; `run` stops at start and lists any that are not.

The credential is read once, when the run starts. An `ach-cli login` token lasts 60 minutes, and the run
cannot refresh it from inside the container: after that, model and tool calls fail, so restart `ach-agent
run`. An `ek-` key does not expire this way, but it is bound to one Environment.

Credentials reach the container by variable name only; their values never appear on a command line,
and the TUI process does not get them.

A login profile's credential is a session token that lives 60 minutes, and the harness reads it once at
boot. `run` prints its expiry to the terminal just before the TUI takes over the screen:

```text
warning: the ACH session token expires at HH:MM UTC (in N min); restart ach-agent run after that
```

After that time model calls fail: restart `ach-agent run`, or use a key profile (`ek-`), which prints no
warning. There is no token refresh.

## Workspace

- The workspace is the launch directory, mounted at the same path inside the container, so paths the
  agent reports are host paths. The script refuses to run from `/`.
- The container runs as your user, so files the agent writes belong to you.
- Files are kept between runs; the conversation starts fresh each run.
- `.ach-state/` in the workspace holds the hydrated skills, prompts and artifacts. Add it to
  `.gitignore`.
- The agent can change or delete any file in the directory, including the Agent CR and prompt when
  they live there. Run it from a working directory, never from `$HOME`.
