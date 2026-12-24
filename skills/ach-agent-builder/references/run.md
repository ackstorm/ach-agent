# Run it locally

From the agent's folder:

- `ach-agent run --tui`: the engine's terminal UI on the agent's session. Quit with `ctrl+c` twice.
- `ach-agent run --tui --ui`: also the page at `http://127.0.0.1:8090/`. "Send events" calls the agent the way
  its channels will ([channels](channels.md)); "Observability" shows each run's timeline (start, model calls
  with time to first token, tool calls), tokens, cost and the log. The page listens on the machine that runs
  the agent: on a remote workspace, forward port 8090.
- `ach-agent run --ui`: the page alone, no terminal needed.
- `ach-agent run --event "<request>"` (or `@file`): one request, the reply on stdout; exit 0 when it
  completed, 1 when it failed, 2 on a usage error. With `--channel <name>`, the request is that channel's
  body.

The TUI and the page are for the user. Tell the user the page's address; never open or drive it, nor the
TUI. Test yourself with one command per request; it waits for the run and exits:

- `ach-agent run --event @body.json --channel <channel>`: the body the sender will send, through the
  channel's routing and prompt ([channels](channels.md)). A body the routing cannot read fails at once,
  with the reason. An agent with no channel, or an a2a or openai one: `ach-agent run --event "<request>"`.
- The reply is on stdout. The last line on stderr says what the run did:
  `ach-agent: run: 44 steps, 53 tool calls (mcp-zoho-desk-ro 32, mcp-gitlab-ro 17, mcp-slack 1), 229 s, $0.31`.
  Its numbers set the limits ([create](create.md)), its servers the Environment's `mcpServers`
  ([environment](environment.md)).

Each run starts a new session; files in the workspace stay.

## Test

- Use the requests the agent will really get, the hardest one included, and read the reply: a run that
  completes can still be wrong.
- A request that writes (a ticket comment, a message, a file in a shared drive) writes for real. Point it
  at a test item, or tell the user before running it.
- The run's last line and its reply say what the agent did. Never check it where it was delivered (the
  message, the ticket): that takes minutes and reads data that is not the agent's.
- A run signed in with `ach-cli login` keeps its token fresh. When model and tool calls fail with 401, the login
  itself ended: `ach-cli login` again; the run picks it up within a minute.
- Locally the agent acts with the user's own identity and permissions. In the cluster it acts with the
  identity its `keyFrom` gives it, which may see less: anything it must read or edit has to be shared with
  that identity.
- The local run starts warnings that are expected: the profile is not loaded (local defaults apply) and
  memory is off.

When it gives the right answer to the hardest request, the agent is ready: draft its Environment
([environment](environment.md)), commit if the user wants it (`SKILL.md`), and say that deployment is the
next step.
