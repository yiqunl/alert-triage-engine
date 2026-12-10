# AlertTriage

An alert noise-reduction and incident-correlation engine for SRE on-call.

It ingests a synthetic alert stream, deduplicates alerts by fingerprint,
correlates them in sliding time windows, evaluates SLO burn rates, groups
alerts into incidents with a timeline and an RCA draft, and simulates
notification routing.

> Status: work in progress. Sections below are filled in as modules land.

## Requirements

- Python 3.12+

## Setup

```bash
python -m venv .venv
# Windows: .venv\Scripts\activate    macOS/Linux: source .venv/bin/activate
pip install -e ".[dev]"
```

## Running tests

```bash
pytest
```

## Running the service

```bash
uvicorn alert_triage.app:create_app --factory --port 8000
```

The SQLite database path comes from `ALERT_TRIAGE_DB` (default `alert_triage.db`);
tables are created on startup. Docker Compose is coming soon.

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

Each alert in the response is `accepted`, `duplicate` (same source, labels, `startsAt`
and status as before), or `rejected` with a reason. Per-source counters are at
`GET /health`.

| Status | Meaning |
|---|---|
| 200 | Request processed; see per-alert outcomes |
| 400 | Body is not valid JSON or not an Alertmanager webhook |
| 422 | `source` query parameter missing |
| 500 | Storage failed; safe to retry, already-stored alerts come back as `duplicate` |

## Scenarios

_Coming soon: storm, flapping, slow burn, cascade._
