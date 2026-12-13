---
name: ach-agent-builder
description: Package a built agent as an ach-agent agent and run it locally. Built means a folder where a working session hydrated and authorized ACH tools and wrote the prompt (AGENTS.md). Use when the user wants to package or turn such a folder into an agent with ach-agent, make an agent with ach-agent, writes or edits an Agent CR (agent.yaml with spec.dev), decides how an agent will be called (webhook, chat, cron, queue), runs one with `ach-agent run` (--tui, --ui, --event), improves one from a transcript, or asks how to install ach-agent. It neither builds the agent nor deploys it.
---

# ACH agent builder

An agent is a folder: an Agent CR (`agent.yaml`), its prompt (`AGENTS.md`) and, when it needs them, skill
folders and a `Dockerfile`. `ach-agent run` runs that folder on this machine as the cluster would, with the
tools of the ACH Environments the folder hydrated; `spec.dev` says what differs locally.

An agent goes through three phases. This skill is the second:

1. **Build**: in a working session, hydrate and authorize the tools and skills the job needs, do the job by
   hand and write what worked into `AGENTS.md`.
2. **Package**: turn that folder into an agent: the Agent CR, its channels, a local run, a draft of its
   Environment. No cluster access, no Environment created.
3. **Deploy**: put it in production through ACH and GitOps. It needs authorization.

A folder that is not built yet (no ACH tools hydrated in it, or no `AGENTS.md` that did the job in a session)
is not packaged: say that building comes first, and stop.

The reference for every field and flag is
https://github.com/ackstorm/ach-agent/blob/main/docs/local-agent.md. Read only the section a step needs.

## Before anything: ach-agent

Run `command -v ach-agent && ach-agent 2>&1 | head -3`. The usage must list `run --tui|--ui|--event` and
`init`, and `grep -q -- '--channel' "$(command -v ach-agent)"` must succeed. Missing or older (it lists
`promote`, or the grep fails: it cannot test a channel the way [run](references/run.md) does): do not search
the disk for it. Ask the user, then install
the latest release:

```sh
v=$(curl -fsSL https://api.github.com/repos/ackstorm/ach-agent/releases/latest | sed -n 's/.*"tag_name": *"\(v[^"]*\)".*/\1/p')
curl -fsSL "https://raw.githubusercontent.com/ackstorm/ach-agent/$v/runtime/bin/ach-agent" -o ~/.local/bin/ach-agent
chmod 0755 ~/.local/bin/ach-agent
```

`~/.local/bin` must be on the PATH. It is a shell script; Docker pulls the images it runs on first use.

## Packaging steps

Work in order, check each step before the next, and when a check fails stop and say what is missing.

| Step | Read | Ends when |
|---|---|---|
| Create | [create](references/create.md) | `agent.yaml` renders and `AGENTS.md` is written for an unattended agent |
| Channels | [channels](references/channels.md) | the user chose how the agent is called and the channel is in `agent.yaml` |
| Run | [run](references/run.md) | the hardest real request gives a right answer locally |
| Environment (unless the user opts out) | [environment](references/environment.md) | `environment.yaml` drafts the agent's own ACH Environment |
| Commit (optional) | this file, below | the folder is committed to the agent's repository |
| Improve | [improve](references/improve.md) | given a transcript or a failed run: the cause is fixed at its source |

## Rules

- Never print, paste or commit a credential. Refer to a secret by its name. A secret the Agent CR reads
  comes from the shell in a local run (key `K` of Secret `S` is `<S>_<K>`).
- Never write a channel the user has not chosen. Read what the agent does, propose one with the reason
  (an event in another system: `webhook`; people asking in a chat: `a2a`; a schedule: `cron`; queued
  messages: `queue`), ask, and wait for the answer.
- Basic tools only: a shell, `curl`, `docker`, `ach-cli`, `ach-agent`, and Python or `jq` when installed.
  Never a browser (Chrome, Playwright, a headless browser): many machines have none.
- Agents are engine-agnostic: `AGENTS.md` and skills never name an engine's tools or paths.
- Copy what works: an existing agent close to this one, the channel examples in the reference.
- Deploying is not part of this skill. It needs authorization to change production, the
  agent's own Environment and the cluster's manifests. When the agent runs right locally, say it is ready
  and that deployment is the next step, for whoever is authorized to do it.

## Commit

Only when the user asks for it.

- `.gitignore` keeps the block `ach-cli` added when it hydrated tools (`.ach/`, `.agents/`, agent config
  with credentials). Never commit those or a file holding a token.
- Never commit what a run produced (reports, files the agent wrote): in a local run the workspace is this
  folder, and that output holds the data of real requests. Add it to `.gitignore`.
- Commit `agent.yaml`, `AGENTS.md`, `environment.yaml`, `skills/` and the `Dockerfile` if there is one.
- Before every push run `gitleaks git --log-opts="HEAD --not --remotes" --redact --no-banner`. Any finding:
  stop.
- Push to the repository the user names, through a merge or pull request when the repository uses them.
