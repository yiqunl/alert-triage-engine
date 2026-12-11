# AI workflow

## What the project does

AlertTriage turns an alert flood into one incident, one root cause and one page. It ingests
Prometheus Alertmanager webhooks and a generic JSON format, drops redelivered webhooks by an
idempotency key, groups related alerts into incidents by fingerprint, and correlates incidents
along the service dependency graph so that a cascade pages once, for its root cause. Each
incident has a lifecycle (`open -> ack -> resolved`), a timeline and an RCA draft, and
notifications are routed by team ownership. A conservation invariant accounts for every alert
received: it was rejected, a duplicate delivery, suppressed, attached to an incident, or is
still pending. The scenario tests assert it midway and at the end, and `/health` shows it live,
so no alert can disappear silently. The `/demo` page runs five scenarios live (storm, cascade,
cascade-reversed, a full-chain storm and slow-burn). A person can act on incidents on the spot:
ack, resolve, reopen, link, unlink, split and comment.

## Why I chose this project

It is a problem I have lived. I spent about six years on database high availability at a large
cloud provider, mostly building internal tooling around failover incidents: log collection,
ticket routing and automated RCA. At a consumer smart-home company I was on call for its North
American databases, where a single database failure would set off database, application and gateway
alerts at once, and the root cause was the hardest one to see. Alert noise is not really a
coding problem. The hard part is judgment: what counts as the same alert, when suppression
turns into a silent failure, and how to find the root cause when the gateway alerts first.
That also made it the right size for three days. It is small enough to finish end to end, and
deep enough that every module has a real trade-off.

## Tools used

Claude Code was the only development interface: design discussion, code, tests and commits all
happened in it. I did not use Copilot or Cursor. The stack is Python 3.12, FastAPI, SQLite
from the standard library and pytest. On every push, GitHub Actions installs the project on a
clean Ubuntu machine and runs the full test suite. Docker Compose is the one-command way to run
it: after `docker compose up --build`, open `/demo`.

## How AI was used

**Rules first, then code.** Before writing code I settled the design with Claude Code and wrote
it into the root `CLAUDE.md`: how fingerprints are layered, that every suppression has a safety
limit, that incidents have only three states, that time must be injectable. Each module got
its own `CLAUDE.md` before work on it started. After that the loop was fixed:
1. The AI proposes and I choose.
2. One small increment at a time, with its tests.
3. When the tests are green, the AI reports the diff, and nothing is committed until I confirm.
4. One branch per module, merged with its full history.

**I made the design decisions.** High-cardinality labels stay out of the fingerprint.
Suppression has an expiry and a cap so it can never silently swallow a real failure. Cascades
find their root by dependency direction, with no re-rooting after the fact. The conservation
invariant is the core assertion of the scenario tests. The AI pushed back too. When I wanted
every demo scenario to use different service names so they would not share incidents, it
showed the cost: three parallel chains in the dependency graph, and hiding the reopen behaviour
the engine is supposed to have. I kept the shared names and added a hint on the page instead. I
logged these exchanges, because they were often worth more than agreement.

**Verification had three layers: reading the diff, running the tests, and running it for
real.** The most instructive AI errors were the ones green unit tests did not show:
- An SQLite connection was created on the wrong thread. Integration tests caught it; a plain
  uvicorn start would have hidden it.
- A BOM written by PowerShell broke rule-file parsing. It only showed when I edited the file
  the way a team would.
- A query became quadratic at storm volume (10x the alerts, 14x slower). A scaled benchmark
  exposed it, and the fix took correlation at 10,000 alerts from about 700 to about 24,000
  alerts per second.

Every decision and error is recorded in [docs/ai-collaboration-log.md](docs/ai-collaboration-log.md)
and [docs/design-journal.md](docs/design-journal.md); the known limitations are in
[docs/production.md](docs/production.md).
