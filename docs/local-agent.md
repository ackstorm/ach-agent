# Local agent

`ach-agent run` runs an agent from a short YAML manifest on your machine: the same harness, engine and
capability (an ACH environment, or a standalone model and MCP servers) as the cluster, in one container,
with no Kubernetes and no S3. The directory you launch
it from is the agent's workspace, and the engine's TUI opens on its session.

## Install

The host needs Docker and, optionally, `ach-cli`. Copy the script onto your `PATH`:

```bash
install -m 0755 runtime/bin/ach-agent ~/.local/bin/ach-agent
```

It runs `ghcr.io/ackstorm/ach-agent-local:latest`; set `ACH_AGENT_IMAGE` to use another image.

An agent that needs tools the image lacks (Node, a browser) keeps a `Dockerfile` beside `agent.yaml`.
`ach-agent run` builds it before every run, Docker's cache making an unchanged build take about a second,
and runs the result. The Dockerfile must start from the runtime image it is given:

```dockerfile
ARG ACH_AGENT_IMAGE=ghcr.io/ackstorm/ach-agent-execution:<version>   # the default is the production base
FROM ${ACH_AGENT_IMAGE}
```

## Authoring flow

1. Create an ACH environment in the Hub with the MCPs, skills, plugins, instructions, prompts and
   artifacts the agent needs. From a plugin the agent gets only its skills, named `<plugin>-<skill>` as
   `ach-cli hydrate` names them for opencode and pi; a plugin's MCP servers must be in the environment
   too, and a native-delivery plugin is skipped. The environment's instructions follow the agent's
   prompt, sorted by name; `filter.exclude.instructions` drops one by name.
2. Get a credential for it: `ach-cli login`, or an `ek-` key in `ACH_KEY` (see Credentials).
3. Write `agent.yaml` and, optionally, its prompt (`AGENTS.md`).
4. `cd` into the directory the agent works on, then run `ach-agent run --config <path>/agent.yaml`. Without
   `--config` it reads `./agent.yaml`, which makes the agent's own directory its workspace.
5. Iterate: edit the manifest or prompt, quit the TUI, run again.

With `engine: {type: pi}` the TUI is the agent loop itself, so it opens once the warm-up turn has finished and the
harness has stopped its RPC process; it resumes the same session.

The harness hydrates the environment at boot and warms the session with one turn before the TUI opens,
so a bad environment, model or credential fails before you type anything.

Quit the opencode TUI with `ctrl+c` twice, or `/exit`; quit the pi TUI with `ctrl+d` on an empty editor, or
`/quit`. That stops the agent and removes the container
(`ach-agent: stopped`). `/exit` is not a pi command: it goes to the model as a prompt, and `ctrl+c` in pi
only clears the editor. The resume hint opencode prints on exit and the
"To resume this session" hint pi prints are their own hints and do not apply here: the session lived in the
removed container, so the next `ach-agent run` starts a new one.

## One request

`ach-agent run --event "<request>"` (or `--event @request.txt`) sends one request in place of the warm-up turn,
prints the agent's final reply on stdout and exits. It exits 0 when the run completes, and also when a
`runStart` hook skips the request (nothing printed). It exits 1 when the run fails or the agent cannot start
(the error and the log tail go to stderr), and 2 on a usage error. No TUI opens and no TTY is needed. The
request reaches the agent as a webhook message, not through an A2A channel. `limits` apply.

## From an Agent CR

`ach-agent init` writes a first Agent CR to `./agent.yaml` (`--config <path>` picks another) and stops if the
file exists, and writes a one-line `AGENTS.md` beside it when there is none. It runs no image. Replace every
`CHANGE_ME` (`ach.environment`, the token-exchange `identity`, `dev.ach.environment`) and the rest with your agent:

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
      environment: CHANGE_ME
    prompt:
      system: {type: file, file: ./AGENTS.md}
```

This is the manifest the cluster runs; `ach-agent run` reads it as it is and is always a dev run. Only `ach-agent run
--tui`, `--ui` and `--event <text|@file>` take it. The launcher renders it with the operator image
(`ghcr.io/ackstorm/ach-agent-operator:latest`, `ACH_AGENT_OPERATOR_IMAGE` overrides it), which checks the whole
Agent and then starts the runtime image as above. A manifest with no `dev` block runs.

`spec.dev` is read only by a dev run, never holds a secret, and restarts nothing in the cluster:

| Key | In a dev run |
|---|---|
| `dev.ach.profile` | The ach-cli profile whose URL and credential replace `ach.baseUrl` and `ach.keyFrom`. Unset: ach-cli's default profile, with a warning. |
| `dev.ach.environment` | Replaces `ach.environment`. |
| `dev.ach.model` | Replaces `ach.model` whole. |
| `dev.standalone.model` | Replaces `standalone.model` whole. |
| `dev.prompt.system` | Replaces `prompt.system`: `type: file` only, the path relative to the manifest. |
| `dev.skills[]` (`name`, `path`) | Adds skill folders; one replaces a skill of the same name. |

A Secret is read from the shell: key `K` of Secret `S` is the variable `<S>_<K>`, upper case, anything outside
`A-Z0-9` turned into `_`. `classifier-webhook` / `secret` is `CLASSIFIER_WEBHOOK_SECRET`. `run` stops and lists
the variables that are unset.

A dev run prints two warnings:

- `WARN profile not loaded; local defaults used`: `profileRef` is not read; the built-in local defaults apply.
- `WARN memory not loaded in a dev run`: `memory` is off.

Workspace persistence and artifacts are off, there is one workspace and one session, `sandbox` and `expose` are
not applied, and the engine is opencode only. Check the manifest against the cluster with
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

`--ui` also serves a page at `http://127.0.0.1:8090/`: a form per channel (webhook headers and JSON body with a
fresh `idempotency-key` per send, an A2A or OpenAI chat box, "run now" for cron, JSON for queue) and the runs,
refreshed every 2 s. An `hmac` webhook is signed by the page (HMAC-SHA256 of the body in `x-hub-signature-256`). `POST /cron`, `/queue` and `/ingress` answer 415 unless the content type is `application/json`. `--ui` alone starts no TUI and no warm-up turn and runs until Ctrl-C; `--ui --tui` does both.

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

## Promote

`ach-agent promote` prints the Agent CR for `agent.yaml` and `deploy.yaml` (beside it, or `--deploy <file>`),
so `ach-agent promote | kubectl apply -f -` deploys it. `deploy.yaml` holds what only production has: the
namespace, the identity the agent runs as, its channels and the Secrets they read. `ach-agent promote --init`
writes a first one: `baseUrl` from the manifest's ach-cli profile, an `openai` channel, commented examples of
the other channel types, and `CHANGE_ME` for each decision left; `promote` refuses the file until none is left.
A full one:

```yaml
metadata: {namespace: achagents}       # metadata.name defaults to the agent's directory name
secretName: agent-finops               # Secret with every {env: NAME} header value, under key NAME
spec:                                  # any Agent CR spec field
  profileRef: {name: default}
  ach:
    baseUrl: https://hub.example
    keyFrom: {tokenExchange: {identity: <service identity>}}
  channels: [...]
```

`promote` copies `agent.yaml` as written, under `spec`, with `ach.environment`, `model` and `mcpServers`
under `spec.ach` and `capabilityServer: ach` set. A manifest with no `ach:` gets `model`, `mcpServers` and `skills`
under `spec.standalone` and `capabilityServer: standalone`, and needs no `spec.ach` in `deploy.yaml`. It
drops `ach.profile`, turns each `{env: NAME}` header into a `secretKeyRef`, and inlines a `prompt.system`
file as text. It copies the lifecycle moments of `hooks` to `spec.hooks` and leaves `hooks.runStart` out: in
the CR it belongs on a channel, so set it on the channel in `deploy.yaml`. A field set in both files is an error. No environment variable is read, so no secret value
is printed. Validate the result with `kubectl apply --dry-run=server -f -`, or without a cluster as
[install.md](install.md#6-a-standalone-agent) shows.

## Manifest

With an `ach:` block the model and tools come from an ACH environment:

```yaml
ach:
  profile: default             # optional: ach-cli profile (local only)
  environment: support-prod    # required
model:                         # required
  name: gemini.gemini-flash-latest
  api: gemini                  # openai | gemini | anthropic; default openai
  thinking: {enabled: true, effort: medium}   # optional
  limits: {context: 524288, output: 65536}    # optional: overrides the limits ACH reports
  params: {temperature: 0.2}                  # optional
mcpServers:                    # optional: added to the environment's MCP servers
  - name: github
    url: https://api.githubcopilot.com/mcp/
    headers:
      Authorization: {env: GITHUB_MCP_AUTH}   # export GITHUB_MCP_AUTH="Bearer …"
prompt:                        # optional
  system: {type: file, file: ./AGENTS.md}     # text | file | ach (+ achFile)
  compose: append                             # append (default) | replace
filter:                        # optional
  include:
    tools: [github.get_pull_request]   # <server>.<tool>
  exclude:
    mcpServers: [mcp-slack]
    tools: [zoho_desk_delete_ticket]
engine: {type: opencode, denyTools: [question]}   # optional
hooks:                         # optional: the Agent CR's hooks, plus runStart for run's own channel
  workspaceStart: {sandbox: {script: "npm ci"}}
  runStart:
    sandbox: {script: ./precheck.sh, stdout: prompt, "on": {"0": continue, "78": skip}}
```

Without `ach:` the agent is standalone: it calls the model endpoint directly and has only the
`mcpServers` and `skills` listed, with no hydration (no prompts or artifacts from an environment):

```yaml
model:
  name: claude-sonnet-5-5
  api: anthropic
  baseUrl: https://api.anthropic.com/v1        # required without ach
  headers:
    x-api-key: {env: ANTHROPIC_API_KEY}
  limits: {context: 200000, output: 64000}     # optional: enables size-based compaction
mcpServers:
  - name: github
    url: https://api.githubcopilot.com/mcp/
    headers: {Authorization: {env: GITHUB_MCP_AUTH}}
prompt: {system: {type: text, text: You review pull requests.}}
filter: {exclude: {tools: [delete_repository]}}
skills:
  - name: toolkit
    type: gitlab
    repo: platform/toolkit
    ref: v1.4.0                              # optional: the default branch, read at start
    baseUrl: https://gitlab.example.com      # optional: a self-hosted instance
    headers: {PRIVATE-TOKEN: {env: GITLAB_SKILLS_TOKEN}}
```

Each `skills` entry is one `.tar.gz` archive. Every directory in it with a `SKILL.md` is a skill and is
copied whole (references, scripts, subdirectories) to `skills/<directory name>/`; a skill's own directory
is not searched for nested skills. A `SKILL.md` at the root of a `gitlab`, `github` or `bitbucket` archive
installs as `skills/<entry name>/`. Skills load once, when the agent starts, so an entry without `ref`
follows the default branch at the next start. A failed download, an archive with no `SKILL.md` or two
skills with the same name stop the agent. `filter.exclude.skills` drops skills by name. `headers` go only
to the archive host, not to a redirect target on another host.

A skill you are still writing is a folder, with or without `ach:`:

```yaml
skills:
  - {name: release-notes, type: dir, path: ./skills/release-notes}   # relative to the manifest
```

The folder must hold a `SKILL.md`; it is copied to `skills/<name>/` at the start of every run, so an
edit shows at the next `ach-agent run`, and it replaces a skill of the same name from the environment
or an archive. Every engine loads it the same way. `type: dir` takes only `name` and `path`, and
`promote` leaves it out of the Agent CR: in production the skill comes from the environment or an
archive.

| `type` | Archive URL built | Usual header |
|---|---|---|
| `url` (default) | `url` as written | any |
| `gitlab` | `<baseUrl or https://gitlab.com>/api/v4/projects/<repo>/repository/archive.tar.gz?sha=<ref>` | `PRIVATE-TOKEN` |
| `github` | `<baseUrl or https://api.github.com>/repos/<repo>/tarball/<ref>` | `Authorization: Bearer ...` |
| `bitbucket` | `https://bitbucket.org/<repo>/get/<ref or HEAD>.tar.gz` (Cloud; use `url` for a server) | `Authorization: Bearer ...` |

A model served on your machine (Ollama, vLLM, LM Studio) is reachable from the container as
`host.docker.internal`:

```yaml
model: {name: qwen3-coder, api: openai, baseUrl: "http://host.docker.internal:11434/v1",
        limits: {context: 32000, output: 8000}}
```

| Field | Required | Default | Becomes |
|---|---|---|---|
| `ach.profile` | no | ach-cli's default profile | the Hub URL and credential, read on the host |
| `ach.environment` | with `ach` | | `capability.ach.environment` |
| `model` | yes | | `capability.ach.model` (`name`, `api`, `params`, `thinking`, `limits`) or `capability.standalone.model` (also `baseUrl`, `headers`) |
| `mcpServers` (`name`, `url`, `headers`) | no | none | `capability.ach.mcpServers` or `capability.standalone.mcpServers` |
| `skills` (`name`, `type`, `url` or `repo`, `ref`, `baseUrl`, `headers`) | no, standalone only | none | `capability.standalone.skills` |
| `skills` with `type: dir` (`name`, `path`) | no | none | nothing: local runs only |
| `prompt.system` (`type`: `text`, `file`, `ach`) | no | none | `prompt.system`; a file is read and sent as text |
| `prompt.compose` | no | `append` | `prompt.compose` |
| `filter.include` (`tools`) | no | nothing | `capability.filter.include` |
| `filter.exclude` (`mcpServers`, `tools`, `skills`, `instructions`) | no | nothing | `capability.filter.exclude` |
| `engine.type` (`opencode` or `pi`) | no | `opencode` | `engine.type` |
| `engine.denyTools` | no | none | `engine.denyTools` |
| `limits` (any wire `limits` key, e.g. `maxSteps`, `maxInvocationSeconds`) | no | `maxSteps: 50`, `maxInvocationSeconds: 600` | `limits` |

Every field has the Agent CR's name and shape, so `promote` copies it. `model.api` is the runtime's
`model.type`. A `prompt.system` file is relative to the manifest; in the Agent CR a `file` is a path the
runtime reads, so `run` and `promote` send it as text. `limits.maxStallSeconds` is a runtime limit with
no Agent CR field: `run` takes it, the cluster rejects it in a promoted CR.

`filter.include.tools` entries are `<server>.<tool>`. A server with entries exposes only those tools,
a server with none exposes all, and `filter.exclude` wins over `include`. An entry for a server the
agent does not route stops the agent at start.

A header is `{env: NAME}` (a secret read from your shell) or `{value: …}` (a literal). The value of
`NAME` is sent as is, so an `Authorization` header needs its `Bearer ` prefix inside the variable. With
`ach:`, an extra MCP server is never sent the ACH credential, and a name the environment already has is
an error at start.

`model.limits` sets the context and output window the engine compacts against. With `ach:` it
wins over the limits ACH reports for the model; set it only when the model's real window differs.

`engine.denyTools` hides native engine tools from the model. With opencode a name is a permission action:
`read`, `edit`, `glob`, `grep`, `shell`, `webfetch`, `websearch`, `question`, `skill`, `browser`
(`opencode debug agents` prints the ones in use). The shell is `shell`: `bash` matches nothing there, and
opencode names are not checked. Subagents are always denied with opencode, and pi has none. With pi the names are `read`, `bash`, `edit`, `write`, `grep`, `find`, `ls`,
`codemode`, `tool_search`; a name that is not a pi tool is an error at start. It is not a
boundary: `bash` reaches what a denied tool would. With opencode, `execute` (Code Mode) is always denied, so
MCP tools are called directly.

Unknown keys are an error. Paths resolve relative to the manifest. Compaction and timeouts are
internal defaults of `run`. `limits.maxSteps` caps the engine steps of one turn: at the cap opencode
disables tools and the turn ends without a reply (pi: see Engines), so a long task (a report, a multi-deck edit) needs
a higher value, e.g. `limits: {maxSteps: 400, maxInvocationSeconds: 3600}`. There are no channels:
paste what a channel would send into the TUI.

`hooks` takes the lifecycle moments of the Agent CR and `runStart: {control, sandbox}`. That runStart
applies to `run`'s own channel: the warm-up turn, `--event`, and nothing typed in the TUI. Each field
works as in [install.md](install.md#hooks). Both places run in the one container. A `control` hook gets
only the runtime's `ACH_*` variables: the manifest has no `env` and no `sandbox.forwardEnv`. Integer
`"on"` keys are read as strings, and a bare `on:` is read as `"on"`. A warm-up turn that a hook answers
or skips leaves no session, so `run` prints that and exits 0 without a TUI.

## Engines

`engine.type: opencode` (default) and `engine.type: pi` run the same manifest. pi is PiG, a Go build of the pi coding
agent, shipped as `/opt/pi/pig` in the `ghcr.io/ackstorm/ach-agent-execution-pi:<version>` image (181 MB
against 368 MB for `execution`). With `engine.type: pi` the TUI is the engine itself, so it opens only after the
warm-up turn, resumes the same session, and takes over from the harness.

| Topic | opencode | pi |
|---|---|---|
| `limits.maxSteps` | Native, exact | Soft, can overshoot by a turn or two, ends `failed` with no final answer |
| File tools outside the workspace | Denied by `external_directory` | Allowed, bounded only by the boundary below |
| `model.api` | openai, gemini, anthropic | openai only; others fail at start with a config error |
| `ach-agent run` TUI | Client of the running engine | Is the engine; limits and the MCP check do not apply after the warm-up turn |
| Reasoning tokens in usage | Reported | Null |

`limits.maxSteps` and `maxInvocationSeconds` apply to the warm-up turn only; in the TUI a person is at the
keyboard. A dead MCP server fails the warm-up turn, but pi continues without it in later TUI turns.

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

With `ach:`:

- `ACH_URL` and `ACH_KEY` both set in the environment (CI): used as they are, ach-cli is not called.
- Otherwise the script reads `ach.profile` from the manifest and takes the Hub URL from
  `ach-cli profile show <profile>` and the credential from `ach-cli token --profile <profile>`.

Standalone manifests need neither ach-cli nor `ACH_*`. In both modes every `{env: NAME}` a header names
must be set in your shell; `run` stops at start and lists any that are not.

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
- The agent can change or delete any file in the directory, including the manifest and prompt when
  they live there. Run it from a working directory, never from `$HOME`.
