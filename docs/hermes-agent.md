# HermesAgent (experimental)

A `HermesAgent` runs [Hermes Agent](https://github.com/NousResearch/hermes-agent) as a long-running agent:
`hermes gateway run` in one OpenShell sandbox that the gateway restarts when it exits. Hermes keeps its own
scheduler, memory, learned skills and messaging platforms; the ach-agent runtime (channels, journal, engines) is not
involved. Its model and MCP servers come from the HermesAgent itself (`standalone`) or from an ACH Environment
(`ach`), as an Agent's do.

## Profile and agent

A `HermesProfile` says how HermesAgents run; the HermesAgent says what it is.

| Where | Holds |
|---|---|
| `HermesProfile` | `proxy` (image, `serviceAccountName`, resources, nodeSelector, tolerations, imagePullSecrets), `sandbox.openshell` (image, resources, readyTimeoutSeconds, policy), `persistence.volume` |
| `HermesAgent` | `profileRef`, `capabilityServer`, `standalone` or `ach`, `tts`, `stt`, `config`, `secretRef`; optional `sandbox` and `persistence` overrides |

The HermesAgent's `sandbox.openshell` overrides the profile's per field (policy: network rules by name, filesystem
lists unioned, `landlock` and `process` replaced whole). Its `persistence` replaces the profile's whole; one of the
two must set it.

| Piece | What it is |
|---|---|
| Sandbox | `sandbox.openshell.image` (for example `nousresearch/hermes-agent:v0.23.4`), started without the image's `/init`, as uid 10001 |
| PVC | `persistence.volume`, mounted at `/sandbox/ach`; Hermes' home is `/sandbox/ach/hermes`. Use block storage: Hermes keeps SQLite databases there |
| Credential proxy | StatefulSet `hermes-<name>` running `ach-runtime credential-proxy` from `proxy.image` as `proxy.serviceAccountName`. It holds every credential Hermes uses; Hermes holds only a per-agent bearer for the proxy |
| Secrets | every key of `spec.secretRef` reaches Hermes as an environment variable (`TELEGRAM_BOT_TOKEN`, `SLACK_BOT_TOKEN`, ...) |

```yaml
apiVersion: ach-agent.ackstorm.ai/v1alpha1
kind: HermesProfile
metadata: {name: default, namespace: demo}
spec:
  proxy:
    image: ghcr.io/ackstorm/ach-agent-control:<version>
    serviceAccountName: ach-agent-control
  sandbox:
    openshell:
      image: nousresearch/hermes-agent:v0.23.4
      policy:
        network_policies:
          telegram:
            name: telegram
            endpoints: [{host: api.telegram.org, port: 443, tls: NETWORK_TLS_MODE_SKIP}]
            binaries: [{path: "/**"}]
  persistence:
    volume: {size: 5Gi}
```

## Upgrading to 0.8.13

The 0.8.13 CRDs drop `spec.proxy`, `spec.serviceAccountName` and `spec.ach.tts`/`spec.ach.stt` from `HermesAgent`. A
HermesAgent that still sets them loses those fields when the CRDs are applied, and the operator that is still
running reconciles it without a proxy image: the proxy is down until the new operator runs. Right after the
operator rolls, create the `HermesProfile` that holds the proxy and sandbox settings and update the HermesAgent to
the new spec (`spec.tts` and `spec.stt` replace `spec.ach.tts` and `spec.ach.stt`). Hermes is unavailable in
between; its home volume is kept.

## Capability server

`spec.capabilityServer` is `standalone` (default) or `ach`; exactly one of `spec.standalone` and `spec.ach` is set.

### Standalone

The model and MCP servers are configured on the HermesAgent. `model.api` is `openai` and `params` is unset: Hermes
speaks the OpenAI wire. Header values may reference Secrets.

```yaml
apiVersion: ach-agent.ackstorm.ai/v1alpha1
kind: HermesAgent
metadata: {name: assistant, namespace: demo}
spec:
  profileRef: {name: default}
  standalone:
    model:
      name: gpt-4.1
      api: openai
      baseUrl: https://llm.example.com/v1
      headers:
        Authorization: {secretKeyRef: {name: llm-key, key: authorization}}
    mcpServers:
      - name: docs
        url: https://mcp.example.com/docs
        headers:
          Authorization: {secretKeyRef: {name: docs-mcp, key: authorization}}
  tts: {model: tts-1, voice: alloy}
  stt: {model: whisper-1}
  secretRef: {name: hermes-telegram}
```

### ACH

`spec.ach` is the same block as an Agent's: `baseUrl`, `environment`, `keyFrom` (`tokenExchange` or `secretKeyRef`),
`model` and extra `mcpServers`. With `tokenExchange`, the KeyGrant names `<namespace>/<proxy.serviceAccountName>`.
The model, MCP servers, A2A agents, skills and instructions come from the Environment.

```yaml
apiVersion: ach-agent.ackstorm.ai/v1alpha1
kind: HermesAgent
metadata: {name: assistant, namespace: demo}
spec:
  profileRef: {name: default}
  capabilityServer: ach
  ach:
    baseUrl: https://api.example.com
    environment: agent-hermes
    keyFrom: {tokenExchange: {identity: ai.run@example.com}}
    model: {name: ackstorm.smart}
  tts:
    model: ackstorm.tts
    voice: alloy
    instructions: Speak warmly and slowly.
    instructionsMode: inline
  stt: {model: ackstorm.stt}
  secretRef: {name: hermes-telegram}
  sandbox:
    openshell:
      resources: {memory: 2Gi}
```

## Voice

| Field | Meaning |
|---|---|
| `tts.model`, `stt.model` | the model behind OpenAI `/v1/audio/speech` and `/v1/audio/transcriptions`, served by the capability server |
| `tts.voice` | the voice, written to Hermes' `tts.openai.voice` |
| `tts.instructions` | speaking style; Hermes' own per-call `instructions` are appended to it |
| `tts.instructionsMode` | `instructions` (default) sends the OpenAI `instructions` field; `inline` prefixes the input text with `<instructions>...</instructions>` for models that ignore the field, such as Gemini TTS behind LiteLLM |

The proxy rewrites the body of `POST /v1/audio/speech` when `tts.instructions` is set.

## What the proxy holds

Hermes' sandbox has no credential. Everything goes through the proxy with the per-agent bearer:

| Route | `ach` | `standalone` |
|---|---|---|
| `/v1/<tail>` | `ach.baseUrl/v1/<tail>` with the ACH credential | `standalone.model.baseUrl/<tail>` with the model's headers |
| `/mcp/...`, `/a2a/...` | ACH, with the ACH credential | 404 |
| `/servers/<name>/<tail>` | the `ach.mcpServers` entry, with its own headers, never the ACH credential | the `standalone.mcpServers` entry, with its headers |
| `/hermes/bundle` | hydrated from the Environment | built from the standalone block |

The proxy restarts when a Secret it reads rotates.

## Hydration

At every sandbox start Hermes downloads its `config.yaml`, `ach-skills/` and `.ach/` from the proxy and runs
`.ach/start.py` before the gateway. The keys the proxy writes are rewritten every start; what `spec.config` adds
beside them is kept:

| Source | In Hermes |
|---|---|
| the model (`standalone.model` or `ach.model`) | `model` (provider `custom`, through the proxy); `context_length` from `limits.context`, else from the model's metadata; `agent.reasoning_effort` when thinking is enabled with an effort |
| `tts`, `stt` | `tts.openai`, `stt.openai` (provider `openai`, through the proxy) with `model`; `voice` for TTS; other keys there come from `spec.config` |
| MCP servers (`standalone.mcpServers`, `ach.mcpServers`) | one `mcp_servers` entry each, at `/servers/<name>` on the proxy |
| the Environment's `mcpServers` and `a2aAgents` (`ach`) | one `mcp_servers` entry each, at ACH's `/mcp/<server>` and `/a2a/<agent>/mcp` (a `send_message` tool), through the proxy |
| `skills`, `plugins` (their skills only) | `skills.external_dirs` -> `$HERMES_HOME/ach-skills`; skills Hermes writes itself stay in its home |
| `instructions` (`ach`) | a block in `SOUL.md`, one section per instruction by name |

A change to the Environment reaches Hermes at its next start. A change to `spec`, to the profile, to a value of
`spec.secretRef` or to the operator's start command replaces the sandbox (checked every 30 s); the PVC stays. Deleting
the HermesAgent deletes the sandbox and the PVC.

Hermes has no list of instruction files like opencode's. `SOUL.md` is the only context file it loads for both chat
and cron turns and trusts (a prompt-injection match warns instead of dropping the file), so the instructions go there,
between `<!-- ach:instructions -->` markers. The block is rewritten every start; the rest of `SOUL.md` (Hermes'
default text, or yours) is kept. On a fresh PVC with instructions, `start.py` seeds Hermes' default text first.

Messaging platforms need an egress rule in the sandbox policy, with `tls: NETWORK_TLS_MODE_SKIP` (Hermes does not
trust the supervisor's re-signing CA), as in the profile above.

Cost: Hermes sends about 40k prompt tokens per turn, and its cron jobs run turns on their own. With `ach`, its spend
is capped only by the Environment's budget.
