# OpenCode Go Token Monitor

A dependency-free desktop dashboard that shows near real-time token usage for
the OpenCode `opencode-go` provider. Built with Python and tkinter — standard
library only, no `pip install` step.

**New here? Open [QUICKSTART.html](QUICKSTART.html)** in a browser for a visual
step-by-step guide (no API key required).

## Run

```powershell
python token_monitor.py
```

Or double-click `run.bat`. Requires Python 3.8+ with tkinter (included in the
standard Windows and macOS installers).

## Features

- Cards: today's input, output, reasoning, cache read/write tokens, estimated
  cost, and active session count.
- Rolling **tokens/second** chart (last 120 samples).
- Sessions table with the 100 most recently updated sessions; running ones
  highlighted in blue.
- Per-model breakdown.
- Provider switch (`opencode-go` or all providers), refresh interval
  (0.5–5 s), active-only filter.
- Export to CSV and copy summary to clipboard.
- Automatic recovery when the OpenCode service restarts or changes port.

## Data source and privacy

Reads OpenCode's own local HTTP API — the same data the TUI uses:

- `GET /api/session` — cumulative tokens and cost per session
- `GET /api/session/active` — currently running sessions
- `GET /api/experimental/session/stats` — today's aggregated totals and
  per-model breakdown

The server URL is discovered with `opencode api get /api/info` (override with
the `OPENCODE_BASE_URL` environment variable). Authentication is HTTP Basic
using the local service password read at runtime from
`~/.config/opencode/service.json`. **No API key is needed, no credentials are
stored in this repository, and no data is sent off-machine.**

## Repository layout

```
.
├── token_monitor.py   # the app
├── run.bat            # Windows launcher
├── QUICKSTART.html    # browser quickstart guide
├── LICENSE            # MIT
└── .gitignore
```

## License

MIT — see [LICENSE](LICENSE).
