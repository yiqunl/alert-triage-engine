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

_Coming soon (Docker Compose)._

## Scenarios

_Coming soon: storm, flapping, slow burn, cascade._
