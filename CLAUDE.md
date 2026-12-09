# CLAUDE.md — AlertTriage (alert-triage-engine)

Guidance for Claude Code when working in this repository.

## What this project is

An alert noise-reduction and incident-correlation engine for SRE on-call.
It ingests a synthetic alert/metric stream, deduplicates by fingerprint,
correlates alerts in sliding time windows, evaluates SLO burn rates,
aggregates incidents with a timeline and an RCA draft, and simulates
notification routing.

Data flow:

```
generators (storm / flapping / slow-burn)
  -> ingest API (validate, idempotency)
  -> fingerprint (normalize labels, dedup)
  -> correlate (sliding window, root-cause rules, flapping suppression, backpressure)
  -> incidents (lifecycle, timeline, RCA draft)
  -> burnrate (multi-window SLO alerts)
  -> notify (route by severity + on-call schedule; output to log/file)
```

All data is synthetic. Never add real production data, real IPs, credentials,
or material from any past employer.

## Tech stack

- Python 3.12, FastAPI, SQLite (stdlib `sqlite3`), pytest
- Docker Compose for one-command startup
- Keep dependencies minimal; justify any new one in the commit message.

## Layout

```
src/alert_triage/
  ingest/        FastAPI ingest, validation, idempotency, persistence
  fingerprint/   fingerprint generation, label normalization, dedup store
  correlate/     sliding-window correlation, root-cause rules, flapping suppression, backpressure
  burnrate/      multi-window SLO burn rate (1h fast / 6h slow), minimum-sample gate
  incidents/     incident state machine, timeline, RCA draft
  notify/        routing simulation (severity + on-call schedule)
  generators/    scenario generators: storm, flapping, slow-burn
  api/, cli/     query incidents, manual ack, run scenarios
  clock.py       injectable clock (see "Time" below)
tests/
  unit/          pure logic: normalization, window edges, burn-rate math, suppression rules
  integration/   generator -> ingest -> correlate -> incident end to end
  scenario/      storm -> exactly 1 incident; flapping suppressed; slow burn fires burn-rate alert; cascading failure
docs/
  design-journal.md   decisions and trade-offs, written as we go
```

## Core design rules (do not change without discussing first)

1. **Fingerprint** = hash(service + metric + normalized labels). High-cardinality
   labels (instance, pod, IP, request id) are excluded from the fingerprint and
   kept only in alert details. Fingerprint groups; details locate.
2. **Idempotency**: ingest is at-least-once. Idempotency key = fingerprint +
   source event id, enforced by a UNIQUE index. A duplicate delivery only
   updates count and last-seen time.
3. **Correlation**: rule-based (explainable, testable) plus time window.
   Sliding window; an incident closes after a quiet period.
4. **Suppression must never silently swallow a real outage**: every suppression
   rule has an expiry and a cap; suppressed counts stay visible; exceeding the
   cap escalates.
5. **Burn rate**: multi-window (1h fast -> page, 6h slow -> ticket) with a
   minimum-sample threshold; below the threshold, never fire.
6. **Flapping damping**: open an incident only after M fires in N minutes;
   resolve only after X minutes quiet.
7. **Backpressure**: during a storm, aggregate by fingerprint (in-process queue +
   per-fingerprint counters). Repeated alerts only bump counters instead of
   running full correlation. Trade detail freshness for ingest availability.
8. **Time**: use event time, with a lateness bound (e.g. 5 min); later events
   are flagged, not dropped silently.
9. **Storage**: SQLite on purpose (zero config, reproducible). Production path
   (Postgres + time partitioning) is documented as a limitation, not built.

## Time

All time-dependent code takes a `Clock` (injectable). Never call
`datetime.now()` / `time.time()` directly in domain code. Tests use a fake
clock and advance it explicitly — no `sleep()` in tests. Scenario tests must be
deterministic and run in milliseconds.

## How to work in this repo

- One small task at a time. State inputs, outputs, and edge cases before
  writing code. Do not write a whole module in one step.
- Every new piece of logic comes with tests in the same change.
- Edge cases that must always be tested: empty window, single alert,
  fingerprint collision, zero samples, window boundary, late event.
- Keep the code explainable: Colin must be able to walk through every module
  in an interview. Prefer clear code over clever code; cut complexity that
  can't be explained.
- Record notable decisions and trade-offs in `docs/design-journal.md`.

## Commits

- Small, frequent commits; one logical change each. Real, descriptive messages.
- When AI-generated code is found wrong and fixed, commit the fix separately:
  `fix(<module>): AI-generated X was wrong, changed to Y because Z`.
- Never squash, rebase, amend pushed commits, or force-push. History must show
  the real development progression.

## Commands

```
pip install -e ".[dev]"     # install
pytest                      # all tests
pytest tests/unit           # fast unit tests
docker compose up           # run the service
```

(Update this section as the commands become real.)
