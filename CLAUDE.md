# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Parse Apple Health export into the database (run once before starting server)
python3 parse.py                          # expects export.xml in project root
python3 parse.py /path/to/export.xml      # custom XML path
python3 parse.py export.xml health.db     # custom XML + DB path

# Run the server (dashboard at http://localhost:8765)
python3 server.py
# or
uvicorn server:app --host 0.0.0.0 --port 8765 --reload
```

Dependencies: `fastapi`, `uvicorn`, `python-multipart` (for file upload).

## Architecture

Two-file pipeline: **parse.py** → **health.db** ← **server.py** → browser

### parse.py — XML importer
Streams `export.xml` via `iterparse` (memory-efficient for large Apple Health exports). Extracts four metric types mapped from Apple's `HKQuantityTypeIdentifier`/`HKCategoryTypeIdentifier` names to internal short names: `hrv`, `heart_rate`, `resting_heart_rate`, `sleep`.

Writes to a single `records` table with a unique index on `(type, source, start_date, end_date)` for deduplication. Always does a full re-import (clears existing data first).

### server.py — FastAPI backend
Serves the dashboard at `/` and exposes all data via `/api/*` endpoints. Key design decisions:

- **`DUR_MIN` expression**: The `GENERATED ALWAYS` column in the schema is broken because SQLite's `julianday()` can't parse `+0200` timezone offset strings. Duration is computed inline in every query using `substr(..., 1, 19)` to strip the timezone before passing to `julianday()`.
- **`APPLE_SRC_FILTER`**: Most endpoints default to `apple_only=True`, filtering to sources matching `%Apple%`, `iPhone`, or `Health` to exclude third-party apps (Zepp, Mi Fit, etc.).
- **Sleep date key**: Sleep records are grouped by `end_date` (wake-up date), not `start_date`.
- **`/api/ingest`**: Accepts incremental pushes from an iOS Shortcut. Uses `INSERT OR IGNORE` (not re-import). Maps Shortcuts' type names (e.g., `HeartRateVariability`) to internal names.
- **`/api/import`**: Accepts an uploaded XML file, saves it as `export.xml`, then spawns `parse.py` as a subprocess in the background.
- **`/api/llm-context`**: Assembles a structured text block (7-day averages + daily log) for use as LLM context. Includes hardcoded personal context in the response — update this section when personal context changes.

### static/index.html — Single-page dashboard
Vanilla JS + Chart.js (CDN). No build step. All chart state is in a `charts` object; charts are destroyed and recreated on each `loadAll()` call. The AI chat panel calls the Gemini API **directly from the browser** using a key stored in `localStorage`; the server only provides the context payload via `/api/llm-context`.
