# iCloud Calendar MCP

Small MCP stdio server for iCloud Calendar over CalDAV.

It is intentionally simple:

- talks to iCloud CalDAV directly;
- stores event metadata in SQLite so update/delete can survive process restarts;
- expands recurring events for date-range reads;
- returns diagnostics from `get_events` so parsing gaps are visible.

## Install

```bash
python3 -m pip install -r requirements.txt
```

## Run

Use an Apple app-specific password, not your Apple ID password.

```bash
export ICLOUD_USERNAME="you@icloud.com"
export ICLOUD_PASSWORD="app-specific-password"
python3 server.py
```

Optional environment variables:

```bash
ICLOUD_CALDAV_URL=https://caldav.icloud.com
ICLOUD_CALDAV_CACHE=~/.local/share/icloud-calendar-mcp-clean/cache.sqlite3
ICLOUD_CALDAV_MAX_BODY_BYTES=10485760
```

## Codex Config

```toml
[mcp_servers.icloud-calendar]
command = "python3"
args = ["/path/to/server.py"]
env_vars = ["ICLOUD_USERNAME", "ICLOUD_PASSWORD"]
```

## Tools

- `list_calendars`
- `get_events`
- `create_event`
- `update_event`
- `delete_event`

`delete_event` accepts a UID, href, or URL. If a UID is not cached yet, pass
`calendar_id`, `start_date`, and `end_date` so the server can resolve it first.
