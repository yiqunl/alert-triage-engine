# AlertTriage

An alert noise-reduction and incident-correlation engine for SRE on-call.

It ingests a synthetic alert stream, deduplicates alerts by fingerprint,
correlates them in sliding time windows, groups alerts into incidents with a
timeline and an RCA draft, and simulates notification routing.

The service receives alerts only, never metrics or health signals. Anything computed
from metrics, such as SLO burn rates, is computed upstream (for example in Prometheus)
and arrives here as an alert. See [SLO burn rates](#slo-burn-rates).

> How it was built with Claude Code: [AI_WORKFLOW.md](AI_WORKFLOW.md). What a production
> deployment would change, and the known limitations: [docs/production.md](docs/production.md).

## Requirements

- Docker with Compose v2 (for example Docker Desktop), or
- Python 3.12+ to run it directly

## Running with Docker Compose

```bash
docker compose up --build -d
```

The service listens on http://localhost:8000; `docker compose ps` shows it as `healthy`
once `/health` answers. The quickest way to see it work is the [demo page](#demo-page) at
http://localhost:8000/demo. Then send a scenario from inside the container (no local Python
needed) and look at the result:

```bash
docker compose exec alert-triage python -m alert_triage.generators send cascade --to http://localhost:8000 --speed 30
curl http://localhost:8000/incidents
docker compose logs -f            # every notification is logged here
```

Tests and in-process scenario reports also run in the image:

```bash
docker compose run --rm alert-triage pytest
docker compose run --rm alert-triage python -m alert_triage.generators report flapping
```

- The SQLite database and the notification file (`notifications.jsonl`) live in the named
  volume `alert-triage-data`, so incidents survive `docker compose restart` and
  `docker compose down`. `docker compose down -v` deletes them, and so does the demo page's
  "Reset demo data" button, which Compose enables (`ALERT_TRIAGE_DEMO_RESET`). A host folder is not used on
  purpose: SQLite's WAL mode needs shared memory and file locks, which are unreliable through
  the file sharing Docker Desktop uses on Windows and macOS.
- `./rules` is mounted read-only. Edit a rule file on the host and call
  `POST /rules/<name>/reload` (see [Tuning how alerts are grouped](#tuning-how-alerts-are-grouped))
  without rebuilding the image.
- The image runs as a non-root user and includes the dev dependencies (pytest, httpx) so the
  commands above work.

## Setup (without Docker)

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -c constraints.txt -e ".[dev]"
```

`constraints.txt` pins every dependency, including indirect ones, to the versions the
tests pass with. Docker and CI install with the same file, so every machine gets the same
versions. `pyproject.toml` lists only the direct dependencies and their minimum versions.

## Running tests

```bash
pytest
```

## Running the service

```bash
uvicorn alert_triage.app:create_app --factory --port 8000 --log-config logging.json
```

The SQLite database path comes from `ALERT_TRIAGE_DB` (default `alert_triage.db`);
tables are created on startup. `logging.json` makes the service's own log lines (each
notification, correlation errors) visible next to uvicorn's; without it only uvicorn logs.

Correlation runs in the background inside the same process: every accepted alert is queued
by fingerprint and a loop turns the queue into incidents a fraction of a second later. Alerts
that were stored but not yet correlated when the service stopped are picked up again on
startup.

### Health and self-monitoring

`GET /health` shows what the service is doing and whether any alert went missing:

```json
{
  "ingest_rate_per_second": 120.5,
  "correlate": {
    "queue_depth": 3,
    "oldest_queued_seconds": 0.4,
    "held_fingerprints": 2,
    "errors": 0,
    "suppressed_by_reason": {"already_resolved": 1}
  },
  "conservation": {
    "received": 900, "rejected": 2, "duplicate": 40, "suppressed": 1,
    "attached": 850, "pending": 7, "balanced": true
  }
}
```

- `ingest_rate_per_second`: alerts received per second, averaged over the last 60 seconds.
- `oldest_queued_seconds`: how long the oldest queued fingerprint has waited, which is the
  correlation lag. During a storm it rises while ingest keeps accepting alerts.
- `conservation`: every received alert is in exactly one bucket. `balanced` is false only if
  an alert went missing, which should never happen.

The response also lists the active rules and the per-source ingest counters.

The project has no schema migrations. If you pull a change that alters the tables, delete
your local database file (`alert_triage.db` and its `-wal` / `-shm` files) and restart.

### Sending alerts from Prometheus Alertmanager

The ingest endpoint accepts Alertmanager's webhook body as-is. Point a receiver at it
and name the source in the query string:

```yaml
receivers:
  - name: alert-triage
    webhook_configs:
      - url: http://localhost:8000/alerts/alertmanager?source=prom-prod-east
```

Or send the sample payload by hand:

```bash
curl -X POST "http://localhost:8000/alerts/alertmanager?source=prom-prod-east" \
     -H "Content-Type: application/json" \
     --data @tests/fixtures/alertmanager_webhook.json
```

### Sending alerts in the generic format

For in-house monitors that can't speak Alertmanager, `POST /alerts/generic` takes a
flat JSON object (or a list of them):

```bash
curl -X POST "http://localhost:8000/alerts/generic?source=legacy-monitor" \
     -H "Content-Type: application/json" \
     --data @tests/fixtures/generic_alert.json
```

It is converted to the same Prometheus alert model: `service` and `metric` become the
`service` and `alertname` labels, `priority` P1–P4 becomes `severity`
(critical/high/warning/info), `tags` are merged into labels (fixed fields win),
`state` triggered/resolved becomes firing/resolved, and `occurred_at` is a Unix
timestamp in seconds.

### Responses

Each alert in the response is `accepted`, `duplicate` (same source, labels, `startsAt`
and status as before), or `rejected` with a reason. Duplicates are detected from the
alert's content, never from IDs supplied by the sender. Per-source counters are at
`GET /health`.

| Status | Meaning |
|---|---|
| 200 | Request processed; see per-alert outcomes |
| 400 | Body is not valid JSON or not in the expected format |
| 422 | `source` query parameter missing |
| 500 | Storage failed; nothing from this request was stored (one transaction per request), safe to retry |

## Tuning how alerts are grouped

Alerts are grouped into incidents by a **fingerprint**: a hash of selected labels.
Which labels are selected is set in [`rules/fingerprint.toml`](rules/fingerprint.toml)
(path from `ALERT_TRIAGE_RULES`). The default rule drops high-cardinality labels
(`instance`, `pod`, `container`, `host`, `ip`, `request_id`, `trace_id`), so the same
problem on many pods becomes one incident while each alert keeps its full labels. It also
drops `severity`: a warning and a critical version of the same alert are one problem, and
the more severe alert raises the incident's severity. For the same reason it drops `long` and
`short`, the window labels of upstream burn-rate alerts (see [SLO burn rates](#slo-burn-rates)).

A team that finds its alerts too fragmented, or too coarse, asks for a rule:

```toml
[[rules]]
id = "checkout-by-region"
version = 1
priority = 10
scope = { service = "checkout-api" }   # or { service = "...", alertname = "..." }
include_labels = ["region"]            # or exclude_labels = [...]
```

- The highest-priority rule whose scope matches wins; the single global rule has the
  lowest priority and catches everything else.
- `service` and `alertname` are always part of the fingerprint.
- The fingerprint is not the dedup key. Dedup uses all labels, so alerts from
  different pods are never dropped as duplicates.

Apply an edited file without restarting:

```bash
curl -X POST http://localhost:8000/rules/fingerprint/reload
```

An invalid file is rejected with `422` and a message naming the rule; the previous
rules stay active.

Every rule `version` is permanent. The first time an `(id, version)` is loaded, its content
is recorded in the database, so incidents that record "rule `default` version 1" always mean
the same rule. Changing a rule without bumping its version, or lowering a version, is
rejected, even after a restart. The service also refuses to start with an invalid file. The active
rules are listed in `GET /health`.

### Correlation settings

`rules/correlate.toml` (path from `ALERT_TRIAGE_CORRELATE_RULES`) uses the same rule
structure: `id`, `version`, `priority` and `scope`, the same selection and the same version
rules. It holds the correlation engine's settings: the reopen window, aggregation,
the quiet period and flapping detection, each described below. A
service rule only needs the settings it overrides; anything it leaves out comes from the
global rule, which must set them all. Reload it with
`curl -X POST http://localhost:8000/rules/correlate/reload`.

### Service dependencies

`rules/dependencies.toml` (path from `ALERT_TRIAGE_DEPENDENCIES`) lists which services each
service calls:

```toml
version = 1
link_window_minutes = 15
[depends_on]
gateway = ["checkout-api", "search-api"]
checkout-api = ["orders-db", "payments"]
```

Failures travel against the arrows: when `orders-db` fails, `checkout-api` and `gateway`
alert too. The engine uses this graph to group those incidents under the one for the
service furthest down the chain. Cycles and self-dependencies are rejected when the file is
loaded. The file has a `version` and follows the same version rules as the rule files;
reload it with `curl -X POST http://localhost:8000/rules/dependencies/reload`.

> The reload endpoints have no authentication. They are meant for the demo; a production
> deployment must put them behind auth.

## How alerts become incidents

Every stored alert is handed to the correlation engine, which queues work per fingerprint:
during a storm, thousands of alerts with one fingerprint are a single queue entry. For each
fingerprint the engine decides, in one transaction, where each pending alert goes:

- A firing alert joins the fingerprint's open incident, reopens a recently resolved one, or
  opens a new incident immediately. A more severe alert raises the incident's severity.
- A resolved alert joins the incident of the firing alert it ends.
- Alerts that should not open anything are *suppressed*, never dropped, and the reason is
  stored: `resolved_without_incident` (a resolved with no matching firing),
  `already_resolved` (a firing that arrives after its own resolved, e.g. after a retry) or
  `aggregated_recovered` (see below).

**Aggregation, for alerts that only matter in numbers.** A rule in `rules/correlate.toml`
can set `min_members` for, say, a single node's CPU alert. Those alerts wait (they are
*held*) until enough different members (a member is one source plus one exact label set)
are firing at the same time, then one incident opens for all of them. `escalate` raises the
severity as more members fire, for example `[[10, "P2"], [30, "P1"]]`. A single member that
keeps firing for `hold_minutes` still opens an incident at its own severity, so nothing waits
forever. A member that recovers before any incident opens is suppressed as
`aggregated_recovered`. Aggregation is off by default (`min_members = 0`).

Every received alert is always in exactly one bucket: rejected, duplicate, suppressed,
attached to an incident, or still pending (queued, or held for aggregation). The engine's queue lives in memory, but it can be
rebuilt from the pending alerts in the database after a crash.

## Incident lifecycle

An incident has exactly three states: `open`, `ack` and `resolved`. The only
transitions are open → ack, open → resolved, ack → resolved, and resolved → open
(a reopen). Anything else is rejected. Every change is written to the incident's
append-only timeline together with who made it (`system` or a person), in the same
transaction as the change itself.

**Closing automatically.** When every alert in an incident has resolved (for each
member, the most recent alert is a resolved one), the incident is marked recovered and a
quiet period starts (`quiet_minutes` in `rules/correlate.toml`, default 5). If nothing
fires during the quiet period, the incident is resolved. If something fires again, the
timeline records a flap, the incident stays open and the quiet period starts over once
everything has recovered again. The quiet period is checked against stored timestamps, so
an incident whose quiet period ended while the service was down is closed right after
restart.

**Flapping.** If one alert (one source and label set) fires 3 times within 30 minutes, the
incident is marked as flapping. Its state still changes as usual, but the repeated changes
are meant to be recorded in the timeline only, not sent as new notifications. The mark is
cleared once no alert in the incident has fired more than once in the last 30 minutes. If it
is still flapping after 60 minutes, the timeline records one reminder with how many repeats
were held back. All three numbers are settings in `rules/correlate.toml`.

**Cascades.** When a new incident opens on a service, the engine looks for open incidents
on the services it depends on (directly or not, per `rules/dependencies.toml`) that opened
within `link_window_minutes`. If there are any, the new incident becomes a child of the one
furthest down the dependency chain, so a database outage plus the API and gateway alerts it
causes show up as one group with the database as its root. Groups are one level deep:
every child points at the group's root. The engine never re-roots: if the database incident
opens *after* the gateway's, it stays a separate incident, and both timelines note that the
database is a suspected root cause, waiting for a person to confirm. A root incident only
closes after all of its children have closed.

**Acknowledging locks the incident.** When someone acks an incident (or manually
reopens one), it gets a `manual_lock`: automation can still add alerts, raise the
severity, and mark recovery or flapping, but it can no longer change the incident's
state. In particular, an acked incident is never closed automatically. When all its
alerts have recovered, the timeline records one "awaiting manual resolve" reminder and
the incident waits for a person to resolve it, so every incident someone worked on
gets an explicit close, ready for a post-incident review.

**Recurring within 30 minutes.** When a fingerprint fires again after its incident was
resolved:

| Previous incident | Within the reopen window (default 30 min) | After the window |
|---|---|---|
| Closed automatically | Reopened (back to `open`, timeline says "reopened") | New incident |
| Closed by a person | New incident, linked both ways ("recurrence of" / "recurred as") | New incident |

A person-closed incident is not reopened automatically, because someone has already
confirmed it and may have written up its root cause; a recurrence deserves its own
incident.

Incident severity is P1–P4 (P1 is the most severe). An alert's `severity` label may be
P1–P4, critical/high/warning/info, or page/ticket (P1/P3, used by burn-rate alerts); anything else, or a missing label, is treated as P3
and the original value is noted in the timeline. Severity only goes up. Incidents and their timelines are stored in the same SQLite
database as the alerts.

## Querying and operating incidents

| Endpoint | What it does |
|---|---|
| `GET /incidents?status=&service=&limit=` | Incidents, newest first (default 100, at most 1000) |
| `GET /incidents/{id}` | One incident with its timeline, members, children and notifications |
| `POST /incidents/{id}/ack` | Acknowledge (locks the incident, see above) |
| `POST /incidents/{id}/resolve` | Resolve by hand |
| `POST /incidents/{id}/reopen` | Reopen a resolved incident by hand (locks it) |
| `POST /incidents/{id}/split` | Move some members into a new incident (locks both) |
| `POST /incidents/{id}/link` | Confirm a suspected root cause: put this group under another incident |
| `POST /incidents/{id}/unlink` | Take a child out of its group so it stands on its own again |
| `POST /incidents/{id}/comment` | Add a note to the timeline without taking any action |
| `GET /incidents/{id}/rca` | A Markdown RCA draft built from the incident's recorded data |

A *member* is one alert identity: one source and one full label set. The detail view lists
each member's latest status and labels, so you can see which pods or hosts are behind an
incident even though the fingerprint groups them together.

Manual actions take the person's name in the body, and it is written to the timeline. Every
manual action also takes an optional `comment` (up to 1000 characters) saying why, which is
stored in the same timeline entry; for a split or a link it is recorded on both incidents:

```
curl -X POST http://localhost:8000/incidents/1/ack \
  -H 'Content-Type: application/json' \
  -d '{"actor": "colin", "comment": "replica lag, failing over to db-replica-02"}'
```

A blank comment is treated as no comment. A refused action (`409`, `422`) records nothing.

To write a note without taking any action (progress, what you found), post a comment on its
own. Any incident can be commented, including resolved ones:

```
curl -X POST http://localhost:8000/incidents/1/comment \
  -H 'Content-Type: application/json' -d '{"actor": "colin", "comment": "rolled back, watching"}'
```

It adds one `commented` entry to the timeline and changes nothing else: no status change, no
lock (the engine still updates the incident) and no notification. The RCA draft lists it in
its timeline. Here the comment is required; a blank one is `422`.

**Splitting.** When one incident turns out to be two problems (say, two of the database
hosts fail for a different reason), move their members out:

```
curl -X POST http://localhost:8000/incidents/1/split \
  -H 'Content-Type: application/json' \
  -d '{"actor": "colin", "members": [{"source": "legacy-monitor", "label_hash": "..."}]}'
```

The members' alerts move to a new incident with the same fingerprint and the same parent.
Its severity comes from the moved members. Both incidents are locked, both timelines record
who split them, and the split itself sends no notification. After that, each member's new
alerts go to the incident its latest alert is in; members that were never seen before go to
the original incident. You cannot split a resolved incident (`409`), and you must leave at
least one member behind (`422`).

**Confirming a root cause.** The engine never re-roots a cascade on its own (see
*Cascades* above). When the database incident opens after the API's, you get two groups and
a "suspected upstream root" note. A person confirms it by linking the later group under it:

```
curl -X POST http://localhost:8000/incidents/2/link \
  -H 'Content-Type: application/json' -d '{"actor": "colin", "parent_id": 3}'
```

The linked incident and its children all move under the new root, so the group stays one
level deep. They are locked, both timelines record who linked them, and the timeline notes
whether the dependency graph agrees (linking against the graph is allowed: people know more
than the graph). From then on they are children, so their escalations no longer page. Only a
group root can be linked, and only under another root; both must be open (`409` otherwise).

**Undoing a link.** If an incident turns out to be a separate problem, take it out of its
group, whether the engine linked it from the dependency graph or a person did:

```
curl -X POST http://localhost:8000/incidents/2/unlink \
  -H 'Content-Type: application/json' -d '{"actor": "colin", "comment": "its own bad deploy"}'
```

It becomes a root of its own again and stays locked, so the engine will not link it back
(the engine only links incidents when they open). Only that incident moves; the others in the
group stay where they are. Both timelines record who did it, its team gets a ticket because it
is now theirs, and its later escalations notify normally. The former parent no longer waits
for it before closing. Only an open child can be unlinked (`409` otherwise).

**RCA draft.** `GET /incidents/{id}/rca` returns Markdown built from a template, without an
LLM. Every line comes from recorded data: a summary (severity, opened, acknowledged,
resolved, duration), the impact (members, sources, downstream incidents), the timeline, the
root-cause clues the engine and people recorded (parent, suspected upstream root, manual
links, splits, recurrences, flapping), noise reduction (deliveries -> alerts -> members ->
one incident, and suppressed notifications), the notifications sent, and the rule versions
that were applied. The root cause and the action items are left for a person to write. You
can fetch it at any time; for an open incident it describes what has happened so far.

```
curl http://localhost:8000/incidents/3/rca
```

Errors: an unknown incident is `404`; a state change that is not allowed (for example
acking a resolved incident) is `409` and changes nothing; a bad body or query is `422`.

These endpoints have no authentication. They are meant for local demos; a real deployment
must put them behind authentication, like the rule reload endpoints.

## Notifications

Notification routing is simulated: decisions are recorded, nothing is sent to a real pager.
Every change to an incident is a candidate notification. P1 and P2 page someone, P3 opens a
ticket, and P4 is an informational message.

| Change | Notification |
|---|---|
| Incident opened | At its level. A child incident in a cascade only gets an informational message to its own team, so the root cause pages once. An aggregated incident opened because one member kept firing past `hold_minutes` gets a ticket. |
| Severity raised | Only when the level goes up (ticket to page). Suppressed for children and flapping incidents. |
| Reopened | At its level, except for flapping incidents (suppressed). |
| Fired again during the quiet period | Suppressed. |
| Marked flapping | An informational message saying further changes will not notify. |
| Still flapping after `flap_expire_minutes` | One reminder at the incident's own level, so a muted P1 pages again. |
| Recovered while acked | A ticket to the owning team, naming who acked it, asking them to confirm and resolve. |
| Resolved | An informational message to every team that was notified. |
| A more upstream incident opened later | An informational message asking the group root's team to confirm the suspected root cause. |
| A child unlinked from its group by a person | Always a ticket to the child's own team, whatever its severity and even if it is flapping: its escalations were muted while it was a child, so the team must learn it is now theirs. |

Suppressed notifications are counted by reason, so muting is always visible.

Every decision is stored in the `notifications` table with the team and the version of the
teams file at that moment, so history stays accurate after the file changes. `GET /health`
shows `notify.sent_by_level` and `notify.suppressed_by_reason`. Sent notifications are also
logged and, if `ALERT_TRIAGE_NOTIFICATIONS` is set, appended to that file as JSON lines:

```json
{"at": "...", "incident": "INC-1", "level": "page", "teams": ["payments"], "kind": "opened", "message": "INC-1 orders-db ReplicationLagHigh P1 opened"}
```

The notifier reads the incident timeline in order and keeps its position in the database,
in the same transaction as the notifications it records. After a crash it continues where it
stopped: no change is notified twice and none is missed. `python -m alert_triage.generators
report <scenario>` prints the notifications of each scenario.

### Teams

Notifications go to teams, not people. Who in a team gets woken up, rotations and swaps belong
in an on-call tool such as PagerDuty. [`rules/teams.toml`](rules/teams.toml) (path from
`ALERT_TRIAGE_TEAMS`) maps services to teams:

```toml
version = 1
fallback_team = "sre"

[teams]
payments = ["checkout-api", "orders-db", "payments"]
edge = ["gateway"]
sre = []
```

A service that belongs to no team notifies `fallback_team`, so no notification is dropped. A
service may belong to only one team. Like the other rule files, the file has a version,
reloads with `POST /rules/teams/reload` and is listed in `GET /health`.

## SLO burn rates

Burn rates are computed upstream, next to the metrics, and arrive as alerts. This service
does not ingest request counts. The reasons, the multi-window rules and an example
Prometheus rule file are in [docs/slo-burn-rate.md](docs/slo-burn-rate.md).

Burn-rate alerts follow the Pyrra convention: `alertname="ErrorBudgetBurn"` with labels
`service`, `slo`, `long` and `short` (the windows) and `severity` (`page` or `ticket`).
This service then:

- puts every window of one SLO into one incident, because the default fingerprint rule
  ignores `long` and `short`;
- maps `page` to P1 and `ticket` to P3, so a slow burn opens a P3 incident and a fast burn
  escalates it to P1;
- links the incident under a cascade root cause, like any other alert from that service.

## Scenarios

Scenario generators produce synthetic alert traffic for the classic on-call problems. A
scenario is a list of requests, each at an offset from the start, so the same scenario can
be replayed from any moment. Generators are seeded and deterministic.

Scenario tests in `tests/scenario/` replay each one through the real service: HTTP ingest,
idempotency, fingerprinting, correlation and incidents. Only the clock is fake, so a
30-minute scenario finishes in milliseconds and always gives the same result. Every test
checks the conservation equation in the middle of the scenario and at the end.

| Scenario | What happens | Expected result |
|---|---|---|
| `storm` | 500 pods of one service fire the same alert within 90 seconds through Alertmanager; some webhooks are delivered twice; all pods recover after 20 minutes | One incident. Every redelivery counts as a duplicate. The incident closes 5 minutes after the last pod recovers. Nothing is pending at the end. |
| `flapping` | One disk-latency alert fires every 5 minutes and recovers after 1 minute, for 90 minutes | One incident that is never closed or reopened while flapping. It is marked flapping on the third firing, gets exactly one "still flapping" reminder 60 minutes later, closes 5 minutes after the last recovery, and the mark clears one window later. |
| `cascade` | `orders-db` fails, then `checkout-api` and two `gateway` nodes follow within a minute, through the generic format; all recover after 15 minutes | One group rooted at `orders-db`, with both dependents linked directly under it. The root closes only after its children. |
| `cascade-reversed` | The same failure, but `gateway` reports first and `orders-db` last | No re-rooting: three separate incidents. The earlier downstream incidents note a suspected upstream root, and `orders-db` notes which incidents it may be the root of. |
| `cascade-storm` | The hardest case. The `orders-db` cluster (3 nodes) fails first, but its alert needs 3 minutes to fire, so it arrives last. Before it, 40 `gateway` nodes and 300 `checkout-api` pods storm through Alertmanager with redeliveries, the checkout SLO fast-burn alert pages, and an unrelated `inventory-sync` job fails. All recover bottom-up after 15 minutes | About 870 deliveries become 5 incidents (180 duplicates). No re-rooting: when `orders-db` opens, the three earlier incidents on the chain note it as the suspected root, and its RCA shows the earliest `startsAt`. Each of the four on the chain pages once; `inventory-sync` gets a ticket and is not linked to anything. A visible limitation: the burn alert carries `service=checkout-api`, so gateway is also asked whether it is the root; the engine judges by service, not by whether an alert is a symptom. |
| `slow-burn` | Upstream burn-rate alerts for one SLO: the 6h window fires a ticket, 40 minutes later the 1h window fires a page, then both recover | One incident, opened at P3 and escalated to P1 when the page arrives. It closes 5 minutes after both windows recover. |
| `slow-burn-cascade` | The same, but `orders-db` failed 2 minutes earlier | The burn-rate incident is a user-facing symptom and is linked under the `orders-db` root cause. |

### Demo page

Open http://localhost:8000/demo in a browser while the service runs. From there you can:

- run `storm`, `cascade`, `cascade-reversed`, `cascade-storm` or `slow-burn` at a chosen speed (default 20x); each
  scenario says what it tests and what to look for on the page;
- send a single alert through a small form (generic format, source `demo-form`);
- watch the incidents (children indented under their root; the Group column says `child of INC-x`,
  `root of N` or `standalone`), the conservation equation, the
  correlation queue, suppressions by reason and the notification feed, refreshed every second;
- click an incident to see its timeline and members, and act on it as the name in
  "Acting as": add a comment on its own, or send it with the next action (ack, resolve, reopen, show the RCA draft, link the group under another root
  (the suspected upstream root is preselected), unlink a child from its group, or tick members
  and split them out).

A good live run: `cascade-reversed` gives three separate incidents with "may be the upstream
root cause" notes; open the `gateway` and `checkout-api` incidents and link each under
`orders-db` to get one group.

The page has no logic of its own. The service renders each scenario's schedule
(`GET /demo/scenarios/{name}?speed=`, starting now) and the browser posts every request to
the real ingest endpoints, so alerts go through the whole pipeline exactly as with `send`.
`flapping` is not offered live because it takes 90 minutes; use `report flapping`. The page
loads nothing from the internet.

All scenarios run against one system (`orders-db`, `checkout-api`, `gateway`...), so running
them one after another reuses earlier incidents: an alert that matches an open incident joins
it, and one that matches an incident resolved within the reopen window (30 minutes by default)
reopens it. That is the engine working as designed. To show each scenario from scratch, reset
the demo data between runs; the page says so, and reminds you when incidents are already there.

**Starting over.** With `ALERT_TRIAGE_DEMO_RESET=1` (set in `docker-compose.yml`), the page
shows a "Reset demo data" button. After a confirmation it stops any scenario still sending,
then calls `POST /demo/reset` (body `{"actor": "..."}`), which deletes all alerts, incidents,
timelines, notifications and ingest counters in one transaction and clears the in-memory
correlation queue, ingest rate and error count. `/health` is back to zero and still balanced,
and the next incident is `INC-1` again. Rule version history is kept, so a version number
still always means the same rule content. The notification file is an append-only log and is
not touched; the reset itself is logged. Without the variable (the default, for example when
running uvicorn directly) the endpoint returns `404` and the button is hidden.

> Never enable this outside a demo: like every other endpoint it has no authentication, so
> anyone who can reach the service could delete everything.

`GET /notifications?limit=` lists the most recent notification decisions (sent and
suppressed), newest first.

### Running scenarios yourself

```bash
python -m alert_triage.generators list
python -m alert_triage.generators report flapping            # replay in-process, print the timeline
python -m alert_triage.generators send cascade --to http://localhost:8000 --speed 20
python -m alert_triage.generators export storm -o storm.jsonl
```

- `report` replays a scenario in-process with a fake clock and prints each incident's
  timeline and the conservation equation. It needs the dev dependencies
  (`pip install -c constraints.txt -e ".[dev]"`). `--full` shows every timeline entry.
- `send` posts a scenario to a running service in real time. `--speed 20` compresses the
  scenario 20 times. The service's own windows are not compressed: incidents still close 5
  minutes after recovery. A 90-minute flapping scenario is therefore shown with `report`, not
  `send`.
- `export` writes a scenario to a JSONL file: a header line, then one line per request with
  times in seconds from the start. `send` and `report` accept such a file in place of a
  scenario name, so you can edit a scenario and replay it.

## Limitations and the production path

This is a single process on SQLite on purpose: zero setup, reproducible, and scenario tests
that run in milliseconds. [docs/production.md](docs/production.md) covers what a production
deployment would change. It is in Chinese for now and will be translated before submission.

- **Dead man's switch.** The engine cannot report its own death. An always-firing heartbeat
  alert (Prometheus' `Watchdog`) should travel the whole pipeline and check in with an
  external heartbeat service, which pages through a separate channel when check-ins stop.
  `/health` complements this but only proves the process answers HTTP. Not implemented.
- **Scaling.** Ingest is stateless and can run behind a load balancer once replicas share a
  database. Correlation is sharded by fingerprint so that one fingerprint has exactly one
  processor; linking across fingerprints (cascades) becomes a separate serialized step.
  SQLite gives way to Postgres with daily partitions of the alerts table and a retention
  period; all SQL lives in `storage/`, so only that layer changes.
- **Three red lines** when moving to Postgres and several replicas: idempotency stays a
  database constraint (`UNIQUE` + `ON CONFLICT`), never check-then-insert; one fingerprint has
  one processor at a time; and every state change is committed together with its record
  (alert outcome with incident and timeline, notification records with the notify cursor),
  which is what conservation rests on.
- **Known limitations.** No authentication on any endpoint. Notifications go only to the log
  and a file, at most once if the process dies between commit and write. The suspected root
  is judged by service, so a symptom such as an SLO burn alert can be suggested as a root
  (`cascade-storm` shows this). The dependency graph is a static file. In-memory counters
  reset on restart. The alerts table has no retention.
