# How the agent is called

A channel is how work reaches the agent in the cluster. Locally the same channels run, on
`http://127.0.0.1:8080`, and the page of `ach-agent run --ui` sends them events.

## Ask, from the job

Read `AGENTS.md` and the session it came from, then ask the user one question with your guess first. For
example, for an agent that summarises a support ticket: "Will the ticket system call it when a ticket is
created or answered (a webhook), or will people ask it in a chat?"

| The work arrives as | Channel | Example |
|---|---|---|
| An event in another system: a ticket, an alert, a merge request | `webhook` | the ticket system posts the ticket when it changes |
| A person asking, in a chat | `a2a` (agent to agent; reached through the Hub's chat) or `openai` (an OpenAI-compatible endpoint) | "summarise ticket 123" |
| A schedule | `cron` | a report every Monday at 8 |
| Messages another process queues | `queue` | one message per invoice to check |

An agent may have more than one. Copy the closest example from the reference ("The Agent CR" and
"Channels, ports and the page") and fill in:

- **webhook**: `source` (`generic`, or `gitlab`/`github` for their events); `prompt`, the template that turns
  the body into the request (`{{ payload.<field> }}`); `routing`, which keeps one workspace and session per
  subject (`workspaceKey` and `sessionKey: "ticket:{{ payload.ticket_id }}"`; `sessionKey` is required with
  `source: generic`, and a body without that field is rejected); `webhook.auth` with a `secretRef` (a header
  token, or `hmac` when the sender signs the body).
- **a2a** / **openai**: `a2a.auth` or `openai.auth` with a `secretRef` for the bearer the caller sends;
  add `spec.engine.denyTools: [question]`.
- **cron**: `cron.schedule` (cron syntax, `cron.timezone` optional) and `prompt`.
- **queue**: `queue.key`, the queue it reads, and `prompt` over the message fields.

Name each Secret after the agent and its use (`<agent>-webhook`). Its value never goes in a file.

## Try it locally

With `ach-agent run --ui` running ([run](run.md)), send each channel what its source will send, with `curl`
(`-H 'content-type: application/json'` on every POST):

- **webhook**: `POST http://127.0.0.1:8080/channels/<channel>/events` with a real body (one sample event from
  the source system, with its ids) and the auth header. `GET http://127.0.0.1:8090/channels` gives the header
  and, for a secret this run generated, its value; a value set in your shell is that one. A body the routing
  cannot read is rejected with the reason.
- **a2a** / **openai**: `ach-agent run --event "<a question a person would ask>"`.
- **cron**: `POST http://127.0.0.1:8090/cron/<channel>` runs it now. It does not tick on its own locally.
- **queue**: `POST http://127.0.0.1:8090/queue/<channel>` with a JSON message. No consumer starts locally.

The user can do the same from the page, `http://127.0.0.1:8090/`, tab "Send events".

`delivery` (sending the result somewhere) is shown on the run, never sent. An inbound secret left unset in
your shell gets a random value for the run, printed at start.

## What changes in the cluster

Tell the user, without doing it: the sending system needs the agent's URL and the Secret's value, set by
whoever deploys the agent; locally nobody outside the machine can reach it.
