# Improve an agent from a transcript or its own feedback

## 1. List the failures

Read the whole transcript before judging any part. For each failure write one line: the turn,
what the agent did, what it should have done. Count wasted turns, not only errors: a step done
twice, a file read again, a tool called to learn what the skill should have said.

- A pasted TUI capture of a local run hides collapsed output; ask for the expanded parts you need. The
  dev port of `ach-agent run --ui` keeps each run's records (`/runs/<id>/trace`) and log lines (`/logs`).
- Date the run, then `git log --since=<date>` the agent repo: a failure may already be fixed.

## 2. Classify each one

| Class | Sign | Fix |
|---|---|---|
| Ambiguous prompt or skill | Two readings were possible and the agent took the wrong one ("the second report": by date or by list order?) | Make the skill say which, and when to ask the user |
| Wrong order in a procedure | A step needs a result a later step produces | Reorder the steps in the skill |
| Contradictory instructions | Two files order opposite things | Keep one, delete the other |
| Silent or wrong tool description | The agent used a tool as described and it did something else (a filter parameter that is ignored, a limit the description never mentions) | Say it in the skill now; report it to the MCP server's owner (its feedback tool, if it has one) |
| Missing script | The agent rebuilt the same shell or JSON work by hand, got it wrong more than once, or broke a rule because no tool could do the job the rule's way | A script in the skill's `scripts/`, with a test |
| Missing capability | No tool can do it | ach-agent or MCP feature request; do not fake it in the prompt |
| Model noise | A one-off slip the instructions already cover | Leave it alone: more rules for it make the prompt worse |

Feedback written by the agent itself is a lead, not a finding. Check each claim against the tools
and the platform before acting: an agent asks for things that cannot exist (an MCP server reading
files inside its sandbox) and overstates gains.

## 3. Fix at the source

- Skill or prompt: in the agent's repository. Write the fix as a general rule ("use only documentation
  for the ticket's exact domain"), never with the case's customer, domain or ticket number. A local run reads them from its folder; a deployed agent
  picks them up when its deployment is updated.
- Tool behaviour: to the MCP server's owner (its feedback tool, if it has one).
- Tools the agent never uses: limit the server with `spec.filter.include.tools` in `agent.yaml`
  ([create](create.md)).
- A changed tool flow (a new way to upload, publish or share): prove it on a scratch resource
  first, delete the resource, then write it into the skill.

## 4. Check

Re-run the request that failed (`ach-agent run --event`, with `--channel` for a channel's body, [run](run.md))
and confirm the fixed steps no longer stall. A request that writes (a deck, a ticket, a message)
runs against a copy, never the user's live data; delete what it created there afterwards.
Note what the fix removed: turns, calls, tokens.
