# Run it locally

From the agent's folder:

- `ach-agent run --tui`: the engine's terminal UI on the agent's session. Quit with `ctrl+c` twice.
- `ach-agent run --tui --ui`: also the page at `http://127.0.0.1:8090/`. "Send events" calls the agent the way
  its channels will ([channels](channels.md)); "Observability" shows each run's timeline (start, model calls
  with time to first token, tool calls), tokens, cost and the log. The page listens on the machine that runs
  the agent: on a remote workspace, forward port 8090.
- `ach-agent run --ui`: the page alone, no terminal needed.
- `ach-agent run --event "<request>"` (or `@file`): one request, the reply on stdout; exit 0 when it
  completed, 1 when it failed, 2 on a usage error.

The TUI and the page are for the user. Tell the user the page's address; never open or drive it, nor the
TUI. Test yourself with `curl`, as the page does:

- Start `ach-agent run --ui` in the background, its output in a file; it is up when that file says `ready`.
  The file also prints the token of each channel secret not set in the shell.
- Send an event: `curl -sS -X POST http://127.0.0.1:8080/channels/<channel>/events -H 'content-type:
  application/json' -H '<auth header>: <token>' -d '<the body the sender will send>'`. It answers `202`, or
  `422` with the reason (a key the body lacks).
- Follow it: `curl -sS http://127.0.0.1:8090/runs` lists the runs, newest first, with state and reply. Ask
  again every 15 seconds while the state is `running`; any other state (`completed`, `failed`, `cancelled`)
  is final.
- Read what it did: `/runs/<id>/trace` is a list of log records, one per model call (`run step`), tool call
  (`run tool`) and the end (`invocation completed`, with tokens and cost). The tools it called:
  `curl -sS http://127.0.0.1:8090/runs/<id>/trace | jq -r '.[] | select(.message == "run tool") | "\(.tool) \(.outcome) \(.duration_ms)ms"'`.
- An agent with no channel: `ach-agent run --event`.

Each run starts a new session; files in the workspace stay.

## Test

- Use the requests the agent will really get, the hardest one included, and read the reply: a run that
  completes can still be wrong.
- A request that writes (a ticket comment, a message, a file in a shared drive) writes for real. Point it
  at a test item, or tell the user before running it.
- The trace says what the agent did. Never check it where it was delivered (the message, the ticket): that
  takes minutes and reads data that is not the agent's.
- A run signed in with `ach-cli login` lasts as long as that token, 60 minutes: after that, model and tool
  calls fail. Restart `ach-agent run`; files in the workspace stay.
- Locally the agent acts with the user's own identity and permissions. In the cluster it acts with the
  identity its `keyFrom` gives it, which may see less: anything it must read or edit has to be shared with
  that identity.
- The local run starts warnings that are expected: the profile is not loaded (local defaults apply) and
  memory is off.

When it gives the right answer to the hardest request, the agent is ready: draft its Environment
([environment](environment.md)), commit if the user wants it (`SKILL.md`), and say that deployment is the
next step.
