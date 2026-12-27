# AetherVM

[![CI](https://github.com/shivamxjoshi/AetherVM/actions/workflows/ci.yml/badge.svg)](https://github.com/shivamxjoshi/AetherVM/actions/workflows/ci.yml)

AetherVM is a lightweight, installable cognitive VM with two ways to run:

- **Browser-native:** open the hosted PWA; it works offline with IndexedDB and
  can enrich investigations with public Wikipedia summaries when online.
- **Local runtime:** run the Python service to use SQLite-backed memory and
  connect to an EpistemeMCP server over stateless Streamable HTTP.

## Ecosystem

```text
┌──────────────────────────────────────────┐
│ AetherVM                                 │
│ PWA + autonomous Python runtime          │
└────────────────────┬─────────────────────┘
                     │ MCP Streamable HTTP
┌────────────────────▼─────────────────────┐
│ EpistemeMCP                              │
│ tool orchestration and investigation     │
└───────┬─────────────────┬────────────────┘
        │                 │                 │
┌───────▼──────┐  ┌───────▼──────┐  ┌──────▼────────────┐
│ Superpose    │  │ EpistemeOS   │  │ AutoTune-WebLLM   │
│              │  │              │  │                  │
└──────────────┘  └──────────────┘  └───────────────────┘
```

The browser can also run the AetherVM layer by itself: it maintains a
local curiosity queue, performs heuristic investigation, records explicit
cause/mechanism/effect models, and persists state in browser storage. Wikipedia
is an optional source, not a requirement for operation.

## Install the PWA

### GitHub Pages (mobile and desktop demo)

1. In the repository, open **Settings → Pages** and publish the `main` branch
   from the `/ (root)` folder.
2. Visit `https://shivamxjoshi.github.io/AetherVM/` in a browser.
3. On Android/desktop, choose **Install app** or **Add to Home Screen** from the
   browser menu. On iOS, use **Share → Add to Home Screen**.

The hosted demo runs browser-native mode; the Python server is not required.
Install once while online to cache the app shell for offline use. Browser
storage is isolated to that browser/profile and device.

The `Autonomous AetherVM evolution` workflow runs every four hours and can also
be started manually with an optional `inject_topic`. It checks out the four
ecosystem repositories, runs one bounded EpistemeMCP investigation, and commits
the latest 50-cycle history, adaptive strategy state, and `web/live_state.json`.
The hosted PWA reads that state as cloud telemetry and exposes each recorded
EpistemeMCP reasoning trace. Cloud telemetry is read-only; use the workflow
dispatch input to inject a cloud topic.

### Local runtime connected to EpistemeMCP

Python 3.10+ is required.

```bash
git clone https://github.com/shivamxjoshi/AetherVM.git
cd AetherVM
python -m venv .venv
source .venv/bin/activate              # Windows: .venv\Scripts\activate
pip install -r requirements.txt
python -m runtime.vm_server
```

Open [http://127.0.0.1:8080](http://127.0.0.1:8080). The default MCP endpoint is
`http://127.0.0.1:8000/mcp`; edit `aether_config.yaml` to change it. The local
runtime falls back to standalone simulation when the MCP service is unavailable.
Runtime data is stored in `~/.aethervm` by default; set `AETHERVM_DATA_DIR` to
choose another directory.

To run the checks:

```bash
ruff check .
pytest
```

## Runtime design

- **L1:** bounded in-process LRU lookup.
- **L2:** SQLite cache, size-limited with confidence-first, least-recent eviction.
- **L3:** JSON strategy history and bounded adaptive search/collapse thresholds.
- **Causal graph:** SQLite models with `cause`, `mechanism`, `effect`, confidence,
  and source.
- **Heartbeat:** chooses the queued topic with highest uncertainty, calls
  `investigate_and_learn`, updates memory and graph, then records an improvement
  delta. The loop can be paused/resumed from the UI.
- **Cloud evolution:** `python runtime/evolve_once.py` runs one durable cycle.
  `--dry-run` uses temporary state and never changes the repository. Cloud
  history, cache summaries, and strategy cycles are bounded to 50 entries.

The browser runtime uses an in-memory L1, IndexedDB L2, and localStorage L3.
Network lookups target Wikipedia's public REST summary endpoint and degrade to a
local heuristic when offline. Neither runtime treats generated causal models as
verified fact; source and confidence are preserved for review.

## API

The local server exposes:

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/api/state` | VM, heartbeat, MCP, memory, and improvement state |
| `POST` | `/api/heartbeat/toggle` | `{"enabled": true}` or `false` |
| `POST` | `/api/topic` | `{"topic": "...", "uncertainty": 0.8}` |
| `POST` | `/api/memory/prune` | Apply the configured L2 size limit |
| `GET` | `/api/causal-graph` | Stored causal models |

This project is a small runtime and UI adapter; EpistemeMCP and the named
ecosystem components are separate services and are not bundled here.
