# Scripts

This directory contains utility scripts for the Gluesync Bootstrapper project.

## fetch-agents.py

Automatically fetches the latest agents data (the backoffice `AvailableAgents` catalog) from the Gluesync Courier inbound REST API and updates the `agents.json` file in the project root.

### Usage

```bash
COURIER_BACKOFFICE_TOKEN=... python3 scripts/fetch-agents.py
```

### What it does

1. Fetches every `AvailableAgents` row from Courier (`GET <base>/available-agents`)
2. Turns the Courier string values back into the types `agents.json` always had (booleans for the bit columns, a number for `id`), leaves out null columns and sorts the rows by `id`
3. Renames `moduleType` to `type` for compatibility
4. Saves the processed data to `agents.json` in the project root (`{"data": [...], "hasNextPage": false}`)

### CI Integration

The `fetch_agents` job (stage `prepare`) runs this script on `main`, on the release tags, and on merge requests that can
see `COURIER_BACKOFFICE_TOKEN` (a protected variable: merge requests from unprotected branches skip the job). It does not
commit anything: the fetched `agents.json` is an artifact the build jobs use instead of the committed one, and a failed
fetch fails the pipeline. The full list of jobs is in [`AGENTS.md`](../AGENTS.md) ("Quality gates").

### Dependencies

- `requests` - Already included in `requirements.txt`

### API Configuration

- `COURIER_BACKOFFICE_TOKEN` (required): Courier bearer token, a masked CI/CD variable
- `COURIER_BACKOFFICE_URL` (optional): Courier backoffice base URL, defaults to `https://gluesync.hq.molo17.com/api-inbound/backoffice`

Courier is reachable from the HQ network only, so the `fetch_agents` job runs on the HQ runners (default `gs-runners-hq` tag).
