# Draft the agent's Environment

In the cluster the agent gets its models and tools from one ACH Environment of its own, not from the ones
the folder hydrated. Draft it as `environment.yaml` beside `agent.yaml`, unless the user says not to. It is
a draft: the skill never creates or applies it. Whoever is authorized to deploy reviews it and adds it.

## What goes in

Only what the agent uses, not everything the folder hydrated (the Environment that grants the model also
grants many models, tools and plugins the agent never touches):

- `models`: the model in `spec.ach.model.name`, and any other the agent calls.
- `mcpServers`: the servers whose tools the agent called. The page's Observability tab lists each run's
  tool calls, and an MCP tool's name starts with its server's; run the real requests first.
- `skills` and `plugins`: the ones `AGENTS.md` tells it to load.
- `prompts`: the prompt the Agent CR's `spec.prompt` reads from ACH, if it reads one.

Take the exact ids from `ach-cli environment describe <env> -o json` for each Environment in
`dev.ach.environments` (`runtime.models[].id`, `runtime.mcp_servers[].id`, `context.skills[].id`,
`context.plugins[].id`). Never invent an id.

## The file

```yaml
apiVersion: ach.ackstorm.ai/v1alpha1
kind: Environment
metadata:
  name: agents-<name>             # the same name as spec.ach.environment in agent.yaml
spec:
  runtime:
    models: [<model>]
    mcpServers: [<server>, <server>]
    a2aAgents: []
  context:
    prompts: [<prompt>]           # leave out when the Agent CR reads its prompt from a file
    skills: [<skill>]
    plugins: [<plugin>]
  authorizedTeams: [CHANGE_ME]    # the team that runs the agent's identity; the deployer knows it
  budget:
    maxBudget: CHANGE_ME          # spend limit; the run's cost on the page helps estimate it
    budgetDuration: 30d
  description: |
    Agent <name>: <what it does, in one line>.
```

Set `spec.ach.environment: agents-<name>` in `agent.yaml`. Show the user the file and why each entry is there.
