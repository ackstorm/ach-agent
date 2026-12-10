---
name: ach-agent-builder
description: Turn a working session into an ach-agent agent and keep it in its own repository. Use when the user wants to build an agent with ach-agent, has a folder with an AGENTS.md and hydrated ACH tools that should become an agent, writes or edits an Agent CR (agent.yaml with spec.dev), runs one locally with `ach-agent run` (--tui, --ui, --event), or asks how to install ach-agent. Stops at the commit to the agent's repository; it does not deploy to a cluster.
---

# ACH agent builder

An agent is a folder: an Agent CR (`agent.yaml`), its prompt (`AGENTS.md`) and, if it needs them, skill
folders and a `Dockerfile`. `ach-agent run` runs that folder on this machine exactly as the cluster would,
with the `spec.dev` block saying what differs locally. The full reference is
https://github.com/ackstorm/ach-agent/blob/main/docs/local-agent.md; read the section you need there.

Work through the steps in order. Check each one before the next, and stop and say what is missing when a
check fails.

## 1. Prerequisites

- Docker running: `docker info`.
- ach-cli signed in: `ach-cli whoami`. If not, `ach-cli login`.
- ach-agent on the PATH and current: `ach-agent` prints a usage that lists `run --tui`, `--ui` and `init`.
  Missing or older (it lists `promote`): ask the user before installing, then
  ```sh
  v=$(curl -fsSL https://api.github.com/repos/ackstorm/ach-agent/releases/latest | sed -n 's/.*"tag_name": *"\(v[^"]*\)".*/\1/p')
  curl -fsSL "https://raw.githubusercontent.com/ackstorm/ach-agent/$v/runtime/bin/ach-agent" -o ~/.local/bin/ach-agent
  chmod 0755 ~/.local/bin/ach-agent
  ```
  It is a shell script; the images it runs are pulled by Docker on first use.

## 2. Start the agent's folder

The folder is the agent's repository. Give it the agent's name (lowercase, digits and `-`).

- **From a folder that already works in a session** (an `AGENTS.md` written while doing the job by hand,
  ACH tools hydrated in it): keep `AGENTS.md` as the prompt, and list the Environments the folder uses with
  `ls .ach/`.
- **From nothing:** make the folder and write `AGENTS.md` with the user.

Then run `ach-agent init` in the folder. It writes `agent.yaml`, never over an existing file, and a one-line
`AGENTS.md` only when there is none.

## 3. Fill in the Agent CR

Replace every `CHANGE_ME` and the example parts of `agent.yaml`:

- `metadata.name`: the agent's name.
- `spec.ach.environment`, `spec.ach.keyFrom` and `spec.ach.model`: what the cluster will use. Ask the user;
  if they do not know yet, leave the `CHANGE_ME` values with a comment saying so. A local run does not read
  them.
- `spec.prompt`: in the cluster the prompt is usually served by ACH; locally `spec.dev.prompt` points at the
  file.
- `spec.channels`: how the agent is called in the cluster (a webhook, a chat over A2A or OpenAI, a cron,
  a queue). Remove the example channel if the agent has none yet.
- `spec.dev`, for the local run:
  ```yaml
  dev:
    ach:
      profile: default                  # the ach-cli profile (identity and Hub URL)
      environment: <one Environment>    # see below
    prompt:
      system: {type: file, file: ./AGENTS.md}
    skills:                             # only if the agent has its own skill folders
      - {name: <skill>, path: ./skills/<skill>}
  ```

**One Environment.** An Agent CR names one Environment, while a working folder may have several hydrated.
While building, use the existing Environment that covers most of what the agent needs (`ach-cli
environment list`, `ach-cli environment describe <env>`), and tell the user which tools it lacks. The
agent's own Environment, with everything it needs, is created when it is deployed.

A secret the Agent CR reads (`secretKeyRef`) comes from the shell in a local run: key `K` of Secret `S` is
the variable `<S>_<K>`, upper case, anything outside `A-Z0-9` turned into `_`. Never write a secret value
in any file.

## 4. Write the prompt for an unattended agent

A prompt written during a session assumes a person is watching. Before running, make `AGENTS.md` say:

- The steps in order, with the output format of each.
- When a tool fails or is not signed in, say "could not check <what>", never "not found". "Not found" is
  only for a search that ran and returned nothing.
- Read repositories and documents through their MCP tools. The workspace has no git or cloud credentials,
  so `git clone` and CLIs that need a login fail.
- Keep each search to its subject (one customer, one ticket) and never mix results from others.
- Anything optional ("only if there are references") says what to write when there is nothing.

## 5. Run it locally

From the agent's folder:

- `ach-agent run --tui`: the engine's terminal UI on the agent's session. Quit with `ctrl+c` twice.
- `ach-agent run --tui --ui`: also the page at `http://127.0.0.1:8090/`. "Send events" calls the agent the
  way its channels will (a webhook body, a chat message, a cron run); "Observability" shows each run's
  timeline, tokens and cost.
- `ach-agent run --event "<request>"`: one request, the reply on stdout, exit 0 when it completed.

Test with the requests the agent will really get, the hardest one included, and read the reply: a run that
completes can still be wrong. In a local run the agent acts with the user's own identity and permissions;
in the cluster it will act with the identity its `keyFrom` gives it, which may see less.

## 6. Commit to the agent's repository

- `.gitignore` keeps the block `ach-cli` added when it hydrated tools (`.ach/`, agent config with
  credentials: `.ach/` and `.agents/`). Never commit those or a file holding a token.
- Commit `agent.yaml`, `AGENTS.md`, `skills/` and the `Dockerfile` if there is one.
- Before every push run `gitleaks git --log-opts="HEAD --not --remotes" --redact --no-banner`. Any finding:
  stop.
- Push to the repository the user names, through a merge or pull request when the repository uses them.

## 7. Stop here

Deploying the agent to a cluster is a separate phase that this skill does not do: it needs authorization
to change production, the agent's own Environment and the cluster's manifests. Tell the user the agent is
ready in its repository and that deployment is the next step, for whoever is authorized to do it.
