# Create the agent

## Prerequisites

- Docker running: `docker info`.
- ach-cli signed in: `ach-cli whoami`. If not, `ach-cli login`. A signed-in profile can hydrate several
  Environments; an `ek-` key is bound to one.
- ach-agent installed and current: the first step of `SKILL.md`.

## The folder

The folder is the agent's repository. Give it the agent's name (lowercase, digits and `-`).

It is the built folder (`SKILL.md`): keep `AGENTS.md` as the prompt; the agent's tools are what the folder
hydrated (see `dev.ach.environments` below).

Then `ach-agent init` in the folder: it writes `agent.yaml`, never over an existing file, and a one-line
`AGENTS.md` only when there is none.

## agent.yaml

Replace every `CHANGE_ME` and the example parts:

- `metadata.name`: the agent's name.
- `spec.ach.environment`, `spec.ach.keyFrom`, `spec.ach.model`: what the cluster will use. The Environment
  is `agents-<name>`, the one [environment](environment.md) drafts.
- `spec.prompt.system`: in the cluster the agent reads its prompt from ACH, `{type: ach, ach: agent-<name>}`, a
  Prompt the deployer creates from `AGENTS.md`. `spec.dev.prompt` reads the file in a local run.
- What only the deployer knows stays `CHANGE_ME`, with a comment: the identity in `spec.ach.keyFrom`, and the
  teams and budget of the Environment. Never guess them nor copy them from another agent's files; a local
  run does not read them.
- `spec.ach.model.name`: the model; `ach-cli environment describe <env>` lists the ones an Environment grants. A cheaper one fits short jobs.
- `spec.channels`: how the agent is called, from [channels](channels.md). Remove the example channel until
  then.
- `spec.dev`, for the local run:
  ```yaml
  dev:
    ach:
      profile: default                  # the ach-cli profile (identity and Hub URL)
      environments:                     # filled in from what is hydrated, below
        - <environment granting the model>
        - <tools environment>
        - <another tools environment>
    prompt:
      system: {type: file, file: ./AGENTS.md}
    skills:                             # only for the agent's own skill folders
      - {name: <skill>, path: ./skills/<skill>}
  ```
  Fill in `environments` from what is hydrated, without asking the user to pick:
  1. Every directory in the folder's `.ach/` (one per Environment hydrated there), except the one that
     brought this skill (its only content is this skill, as `ach-cli environment describe <env>` shows).
  2. If none of those grants the model (`ach-cli environment describe <env>` lists the models; tools
     Environments usually grant none), add the one hydrated globally, in `~/.ach/`, that grants it. Only
     that one: other global Environments would give the agent tools its job does not use.
  3. Show the user the list and what each Environment brings.

  The run hydrates every Environment in the list and merges their tools.

More, when the agent needs it:

- A chat agent adds `spec.engine.denyTools: [question]`: nobody answers a blocking question over a chat
  channel, so questions go in the reply.
- `spec.filter.include.tools` (entries `<server>.<tool>`) limits a server to the tools the agent uses;
  `spec.filter.exclude.tools` removes the listed ones.
- `spec.limits.maxSteps` and `maxInvocationSeconds`: run the heaviest real request, note turns and minutes,
  and set the limit above that. The comment beside it gives only the numbers and how heavy the request was
  ("12 steps, 105 s on a ticket with 10 threads"), never which request or customer. No notes file: what a run
  measured or produced stays out of the repository.
- A `Dockerfile` only when the agent needs binaries the runtime image lacks (a browser, Node); see the
  reference.

Check: `ach-agent run --event "hello"` starts, prints a reply and exits 0. A render error names the field.

## AGENTS.md or a skill

`AGENTS.md` says who the agent is, what it may do and how it answers. Multi-step procedures, reference
material and scripts go in a skill (`skills/<skill>/SKILL.md` plus `references/` and `scripts/`), loaded only
when needed; the prompt says to load it before the work it covers ("load the <skill> skill before any
<work>"), never how an engine loads it.

## A prompt for an unattended agent

A prompt written during a session assumes a person is watching. Make `AGENTS.md` say:

- The steps in order, and the output format of each.
- When a tool fails or is not signed in: "could not check <what>", never "not found". "Not found" is only
  for a search that ran and returned nothing.
- Read repositories and documents through their MCP tools. The agent's workspace has no git or cloud
  credentials, so `git clone` and CLIs that need a login fail.
- Keep each search to its subject (one customer, one ticket); never mix results from others.
- Every optional part says what to write when there is nothing.
- The result is the final answer, never a file: nobody is there to open it, and in a local run the
  workspace is this folder. "Show the report" becomes "answer with the report".
