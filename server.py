#!/usr/bin/env python3
"""
Apple Health FastAPI server — multi-user.
Each user has their own SQLite database; configure in the USERS dict below.
"""

import sqlite3
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException, Query, UploadFile, File
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# ── User configuration ──────────────────────────────────────────────────────────
# Map URL slug → database path. Add/remove users here.
USERS = {
    "benny": os.path.join(BASE_DIR, "health.db"),
    "wife":  os.path.join(BASE_DIR, "wife.db"),
}

# Inline duration expression — avoids the broken GENERATED ALWAYS column
# (SQLite's julianday() can't parse "+0200" timezone offsets)
DUR_MIN = "(julianday(substr(end_date,1,19)) - julianday(substr(start_date,1,19))) * 1440"

# Only Apple-native sources (excludes Mi Fit, Zepp, Athlytic, Wyze, etc.)
APPLE_SRC_FILTER = "(source LIKE '%Apple%' OR source = 'iPhone' OR source = 'Health')"


def get_db(user: str) -> sqlite3.Connection:
    if user not in USERS:
        raise HTTPException(404, f"Unknown user '{user}'")
    db_path = USERS[user]
    if not os.path.exists(db_path):
        raise HTTPException(503, f"No database for '{user}'. Run: python3 parse.py <export.xml> {db_path}")
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    return conn


def date_filter(from_date: Optional[str], to_date: Optional[str], apple_only: bool = True) -> tuple[str, list]:
    """Return SQL WHERE clause fragment and params for date range + optional Apple-only filter."""
    clauses, params = [], []
    if apple_only:
        clauses.append(APPLE_SRC_FILTER)
    if from_date:
        clauses.append("start_date >= ?")
        params.append(from_date)
    if to_date:
        clauses.append("start_date <= ?")
        params.append(to_date + " 23:59:59")
    return (" AND " + " AND ".join(clauses)) if clauses else "", params


@asynccontextmanager
async def lifespan(app: FastAPI):
    for user, db_path in USERS.items():
        if not os.path.exists(db_path):
            print(f"Warning: no database for '{user}' at {db_path}. Run: python3 parse.py <export.xml> {db_path}")
    yield


app = FastAPI(
    title="Apple Health API",
    description="Query your Apple Health data with advanced filtering",
    version="2.0.0",
    lifespan=lifespan,
)

static_dir = os.path.join(BASE_DIR, "static")
if os.path.exists(static_dir):
    app.mount("/static", StaticFiles(directory=static_dir), name="static")


# ── Root → user selector ────────────────────────────────────────────────────────

@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def root():
    links = "".join(f'<li><a href="/{u}/">{u.capitalize()}</a></li>' for u in USERS)
    return f"""<!DOCTYPE html><html><body style="font-family:sans-serif;padding:2rem">
    <h2>&#x2665; Health Dashboard</h2><ul>{links}</ul></body></html>"""


# ── Dashboard (inject BASE_PATH so JS fetch calls use the right prefix) ─────────

@app.get("/{user}/", response_class=HTMLResponse, include_in_schema=False)
@app.get("/{user}", response_class=HTMLResponse, include_in_schema=False)
def dashboard(user: str):
    if user not in USERS:
        raise HTTPException(404, f"Unknown user '{user}'")
    with open(os.path.join(static_dir, "index.html")) as f:
        html = f.read()
    return html.replace(
        "</head>",
        f'<script>window.BASE_PATH = "/{user}";</script></head>',
        1,
    )


# ── Meta ────────────────────────────────────────────────────────────────────────

@app.get("/{user}/api/meta")
def meta(user: str):
    conn = get_db(user)
    rows = conn.execute("SELECT key, value FROM meta").fetchall()
    info = {r["key"]: r["value"] for r in rows}

    counts = conn.execute("SELECT type, COUNT(*) as n FROM records GROUP BY type").fetchall()
    info["counts"] = {r["type"]: r["n"] for r in counts}

    sources = conn.execute(
        f"SELECT DISTINCT source FROM records WHERE {APPLE_SRC_FILTER} ORDER BY source"
    ).fetchall()
    info["sources"] = [r["source"] for r in sources]

    date_range = conn.execute(
        "SELECT MIN(start_date) as first, MAX(start_date) as last FROM records"
    ).fetchone()
    info["date_range"] = {"first": date_range["first"], "last": date_range["last"]}

    conn.close()
    return info


# ── Heart Rate ──────────────────────────────────────────────────────────────────

@app.get("/{user}/api/heart-rate")
def heart_rate(
    user: str,
    from_date: Optional[str] = Query(None, description="YYYY-MM-DD"),
    to_date: Optional[str] = Query(None, description="YYYY-MM-DD"),
    source: Optional[str] = Query(None),
    apple_only: bool = Query(True),
    granularity: Literal["raw", "hourly", "daily"] = "daily",
    limit: int = Query(1000, le=50000),
):
    conn = get_db(user)
    df_clause, params = date_filter(from_date, to_date, apple_only)
    src_clause = " AND source = ?" if source else ""
    if source:
        params.append(source)

    where = f"WHERE type = 'heart_rate'{df_clause}{src_clause}"

    if granularity == "raw":
        rows = conn.execute(
            f"SELECT start_date, value, source FROM records {where} ORDER BY start_date DESC LIMIT ?",
            params + [limit],
        ).fetchall()
    elif granularity == "hourly":
        rows = conn.execute(
            f"""SELECT substr(start_date,1,13) as hour,
                       ROUND(AVG(value),1) as avg,
                       ROUND(MIN(value),1) as min,
                       ROUND(MAX(value),1) as max,
                       COUNT(*) as n
                FROM records {where}
                GROUP BY hour ORDER BY hour DESC LIMIT ?""",
            params + [limit],
        ).fetchall()
    else:  # daily
        rows = conn.execute(
            f"""SELECT substr(start_date,1,10) as date,
                       ROUND(AVG(value),1) as avg,
                       ROUND(MIN(value),1) as min,
                       ROUND(MAX(value),1) as max,
                       COUNT(*) as n
                FROM records {where}
                GROUP BY date ORDER BY date DESC LIMIT ?""",
            params + [limit],
        ).fetchall()

    conn.close()
    return [dict(r) for r in rows]


# ── Resting Heart Rate ──────────────────────────────────────────────────────────

@app.get("/{user}/api/resting-heart-rate")
def resting_heart_rate(
    user: str,
    from_date: Optional[str] = Query(None),
    to_date: Optional[str] = Query(None),
    source: Optional[str] = Query(None),
    apple_only: bool = Query(True),
    limit: int = Query(500, le=10000),
):
    conn = get_db(user)
    df_clause, params = date_filter(from_date, to_date, apple_only)
    src_clause = " AND source = ?" if source else ""
    if source:
        params.append(source)

    rows = conn.execute(
        f"""SELECT substr(start_date,1,10) as date,
                   ROUND(AVG(value),1) as avg,
                   ROUND(MIN(value),1) as min,
                   ROUND(MAX(value),1) as max,
                   source
            FROM records
            WHERE type = 'resting_heart_rate'{df_clause}{src_clause}
            GROUP BY date ORDER BY date DESC LIMIT ?""",
        params + [limit],
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ── HRV ────────────────────────────────────────────────────────────────────────

@app.get("/{user}/api/hrv")
def hrv(
    user: str,
    from_date: Optional[str] = Query(None),
    to_date: Optional[str] = Query(None),
    source: Optional[str] = Query(None),
    apple_only: bool = Query(True),
    granularity: Literal["raw", "daily", "weekly"] = "daily",
    limit: int = Query(500, le=10000),
):
    conn = get_db(user)
    df_clause, params = date_filter(from_date, to_date, apple_only)
    src_clause = " AND source = ?" if source else ""
    if source:
        params.append(source)

    where = f"WHERE type = 'hrv'{df_clause}{src_clause}"

    if granularity == "raw":
        rows = conn.execute(
            f"SELECT start_date, ROUND(value,1) as value, source FROM records {where} ORDER BY start_date DESC LIMIT ?",
            params + [limit],
        ).fetchall()
    elif granularity == "weekly":
        rows = conn.execute(
            f"""SELECT strftime('%Y-W%W', start_date) as week,
                       ROUND(AVG(value),1) as avg,
                       ROUND(MIN(value),1) as min,
                       ROUND(MAX(value),1) as max,
                       COUNT(*) as n
                FROM records {where}
                GROUP BY week ORDER BY week DESC LIMIT ?""",
            params + [limit],
        ).fetchall()
    else:  # daily
        rows = conn.execute(
            f"""SELECT substr(start_date,1,10) as date,
                       ROUND(AVG(value),1) as avg,
                       ROUND(MIN(value),1) as min,
                       ROUND(MAX(value),1) as max,
                       COUNT(*) as n
                FROM records {where}
                GROUP BY date ORDER BY date DESC LIMIT ?""",
            params + [limit],
        ).fetchall()

    conn.close()
    return [dict(r) for r in rows]


# ── Sleep ───────────────────────────────────────────────────────────────────────

@app.get("/{user}/api/sleep")
def sleep(
    user: str,
    from_date: Optional[str] = Query(None),
    to_date: Optional[str] = Query(None),
    source: Optional[str] = Query(None),
    apple_only: bool = Query(True),
    stage: Optional[str] = Query(None, description="in_bed | asleep | awake | core | deep | rem"),
    limit: int = Query(200, le=5000),
):
    conn = get_db(user)
    df_clause, params = date_filter(from_date, to_date, apple_only)
    src_clause = " AND source = ?" if source else ""
    stage_clause = " AND sleep_stage = ?" if stage else ""
    if source:
        params.append(source)
    if stage:
        params.append(stage)

    rows = conn.execute(
        f"""SELECT substr(end_date,1,10) as date,
                   sleep_stage,
                   ROUND(SUM({DUR_MIN}),0) as total_min,
                   COUNT(*) as segments,
                   source
            FROM records
            WHERE type = 'sleep'{df_clause}{src_clause}{stage_clause}
            GROUP BY date, sleep_stage, source
            ORDER BY date DESC
            LIMIT ?""",
        params + [limit],
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


@app.get("/{user}/api/sleep/summary")
def sleep_summary(
    user: str,
    from_date: Optional[str] = Query(None),
    to_date: Optional[str] = Query(None),
    source: Optional[str] = Query(None),
    apple_only: bool = Query(True),
    limit: int = Query(90, le=1000),
):
    conn = get_db(user)
    df_clause, params = date_filter(from_date, to_date, apple_only)
    src_clause = " AND source = ?" if source else ""
    if source:
        params.append(source)

    rows = conn.execute(
        f"""SELECT substr(end_date,1,10) as date,
                   ROUND(SUM(CASE WHEN sleep_stage='asleep' THEN {DUR_MIN} ELSE 0 END),0) as asleep_min,
                   ROUND(SUM(CASE WHEN sleep_stage='deep'   THEN {DUR_MIN} ELSE 0 END),0) as deep_min,
                   ROUND(SUM(CASE WHEN sleep_stage='core'   THEN {DUR_MIN} ELSE 0 END),0) as core_min,
                   ROUND(SUM(CASE WHEN sleep_stage='rem'    THEN {DUR_MIN} ELSE 0 END),0) as rem_min,
                   ROUND(SUM(CASE WHEN sleep_stage='awake'  THEN {DUR_MIN} ELSE 0 END),0) as awake_min,
                   ROUND(SUM(CASE WHEN sleep_stage='in_bed' THEN {DUR_MIN} ELSE 0 END),0) as in_bed_min,
                   MIN(start_date) as bedtime,
                   MAX(end_date)   as wake_time,
                   source
            FROM records
            WHERE type = 'sleep'{df_clause}{src_clause}
            GROUP BY date, source
            ORDER BY date DESC
            LIMIT ?""",
        params + [limit],
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


# ── Insights ────────────────────────────────────────────────────────────────────

@app.get("/{user}/api/insights/daily")
def daily_insights(
    user: str,
    from_date: Optional[str] = Query(None),
    to_date: Optional[str] = Query(None),
    days: int = Query(90, le=365),
    apple_only: bool = Query(True),
):
    if not from_date:
        from_date = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")

    conn = get_db(user)
    df_clause, params = date_filter(from_date, to_date, apple_only)

    hrv_rows = conn.execute(
        f"""SELECT substr(start_date,1,10) as date, ROUND(AVG(value),1) as hrv_avg
            FROM records WHERE type='hrv'{df_clause} GROUP BY date""",
        params,
    ).fetchall()

    rhr_rows = conn.execute(
        f"""SELECT substr(start_date,1,10) as date, ROUND(AVG(value),1) as rhr_avg
            FROM records WHERE type='resting_heart_rate'{df_clause} GROUP BY date""",
        params,
    ).fetchall()

    hr_rows = conn.execute(
        f"""SELECT substr(start_date,1,10) as date, ROUND(AVG(value),1) as hr_avg
            FROM records WHERE type='heart_rate'{df_clause} GROUP BY date""",
        params,
    ).fetchall()

    sleep_rows = conn.execute(
        f"""SELECT substr(end_date,1,10) as date,
                   ROUND(SUM(CASE WHEN sleep_stage IN ('asleep','core','deep','rem') THEN {DUR_MIN} ELSE 0 END)/60.0,2) as sleep_hrs
            FROM records WHERE type='sleep'{df_clause} GROUP BY date""",
        params,
    ).fetchall()

    conn.close()

    data: dict[str, dict] = {}
    for r in hrv_rows:
        data.setdefault(r["date"], {})["hrv_avg"] = r["hrv_avg"]
    for r in rhr_rows:
        data.setdefault(r["date"], {})["rhr_avg"] = r["rhr_avg"]
    for r in hr_rows:
        data.setdefault(r["date"], {})["hr_avg"] = r["hr_avg"]
    for r in sleep_rows:
        data.setdefault(r["date"], {})["sleep_hrs"] = r["sleep_hrs"]

    return [{"date": d, **v} for d, v in sorted(data.items(), reverse=True)]


@app.get("/{user}/api/insights/trends")
def trends(
    user: str,
    weeks: int = Query(12, le=52),
    apple_only: bool = Query(True),
):
    from_date = (datetime.now() - timedelta(weeks=weeks)).strftime("%Y-%m-%d")
    df_clause, params = date_filter(from_date, None, apple_only)
    conn = get_db(user)

    def weekly(type_: str):
        return conn.execute(
            f"""SELECT strftime('%Y-W%W', start_date) as week,
                       ROUND(AVG(value),1) as avg, COUNT(*) as n
                FROM records WHERE type=?{df_clause}
                GROUP BY week ORDER BY week""",
            [type_] + params,
        ).fetchall()

    sleep_rows = conn.execute(
        f"""SELECT strftime('%Y-W%W', end_date) as week,
                   ROUND(AVG(sub.daily_sleep),2) as avg_sleep_hrs
            FROM (
                SELECT substr(end_date,1,10) as day,
                       SUM(CASE WHEN sleep_stage IN ('asleep','core','deep','rem')
                               THEN {DUR_MIN} ELSE 0 END)/60.0 as daily_sleep
                FROM records WHERE type='sleep'{df_clause}
                GROUP BY day
            ) sub
            GROUP BY week ORDER BY week""",
        params,
    ).fetchall()

    conn.close()
    return {
        "hrv":              [dict(r) for r in weekly("hrv")],
        "resting_heart_rate": [dict(r) for r in weekly("resting_heart_rate")],
        "heart_rate":       [dict(r) for r in weekly("heart_rate")],
        "sleep_hrs":        [dict(r) for r in sleep_rows],
    }


# ── LLM Context ─────────────────────────────────────────────────────────────────

@app.get("/{user}/api/llm-context")
def llm_context(user: str, days: int = Query(30, le=90)):
    conn = get_db(user)

    notes_row = conn.execute("SELECT value FROM meta WHERE key='personal_notes'").fetchone()
    notes = notes_row["value"] if notes_row else ""

    from_date = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    df_clause, params = date_filter(from_date, None)

    week_from = (datetime.now() - timedelta(days=7)).strftime("%Y-%m-%d")
    wdf, wparams = date_filter(week_from, None)

    def scalar(sql, p):
        r = conn.execute(sql, p).fetchone()
        return round(r[0], 1) if r and r[0] is not None else None

    hrv_7d   = scalar(f"SELECT AVG(value) FROM records WHERE type='hrv'{wdf}", wparams)
    rhr_7d   = scalar(f"SELECT AVG(value) FROM records WHERE type='resting_heart_rate'{wdf}", wparams)
    hr_7d    = scalar(f"SELECT AVG(value) FROM records WHERE type='heart_rate'{wdf}", wparams)
    sleep_7d = scalar(f"""
        SELECT AVG(daily_sleep) FROM (
            SELECT SUM(CASE WHEN sleep_stage IN ('asleep','core','deep','rem')
                           THEN {DUR_MIN} ELSE 0 END)/60.0 as daily_sleep
            FROM records WHERE type='sleep'{wdf}
            GROUP BY substr(end_date,1,10)
        )""", wparams)

    stages = conn.execute(f"""
        SELECT
            ROUND(AVG(CASE WHEN sleep_stage='deep'  THEN stage_hrs END),2) as deep,
            ROUND(AVG(CASE WHEN sleep_stage='core'  THEN stage_hrs END),2) as core,
            ROUND(AVG(CASE WHEN sleep_stage='rem'   THEN stage_hrs END),2) as rem,
            ROUND(AVG(CASE WHEN sleep_stage='awake' THEN stage_hrs END),2) as awake
        FROM (
            SELECT substr(end_date,1,10) as day, sleep_stage,
                   SUM({DUR_MIN})/60.0 as stage_hrs
            FROM records WHERE type='sleep'{wdf}
            GROUP BY day, sleep_stage
        )""", wparams).fetchone()

    daily_rows = conn.execute(f"""
        SELECT d.date,
               ROUND(h.hrv,1)   as hrv,
               ROUND(r.rhr,1)   as rhr,
               ROUND(hr.hr,1)   as hr,
               ROUND(s.sleep,2) as sleep_hrs
        FROM (
            SELECT DISTINCT substr(start_date,1,10) as date
            FROM records WHERE type='hrv'{df_clause}
        ) d
        LEFT JOIN (SELECT substr(start_date,1,10) as date, AVG(value) as hrv
                   FROM records WHERE type='hrv'{df_clause} GROUP BY date) h ON d.date=h.date
        LEFT JOIN (SELECT substr(start_date,1,10) as date, AVG(value) as rhr
                   FROM records WHERE type='resting_heart_rate'{df_clause} GROUP BY date) r ON d.date=r.date
        LEFT JOIN (SELECT substr(start_date,1,10) as date, AVG(value) as hr
                   FROM records WHERE type='heart_rate'{df_clause} GROUP BY date) hr ON d.date=hr.date
        LEFT JOIN (SELECT substr(end_date,1,10) as date,
                          SUM(CASE WHEN sleep_stage IN ('asleep','core','deep','rem')
                                   THEN {DUR_MIN} ELSE 0 END)/60.0 as sleep
                   FROM records WHERE type='sleep'{df_clause} GROUP BY date) s ON d.date=s.date
        ORDER BY d.date DESC LIMIT ?""", params * 5 + [days]).fetchall()

    conn.close()

    lines = []
    if notes.strip():
        lines += ["## Personal Context"] + [f"- {l}" for l in notes.strip().splitlines()]

    lines += [
        "",
        "## Current Status (last 7 days)",
        f"- HRV:        {hrv_7d} ms SDNN",
        f"- Resting HR: {rhr_7d} bpm",
        f"- Avg HR:     {hr_7d} bpm",
        f"- Sleep:      {sleep_7d} hrs/night avg",
    ]

    if stages and any(stages):
        lines += [
            f"- Deep sleep: {stages['deep'] or 0} hrs/night",
            f"- Core sleep: {stages['core'] or 0} hrs/night",
            f"- REM sleep:  {stages['rem']  or 0} hrs/night",
            f"- Awake:      {stages['awake'] or 0} hrs/night",
        ]

    lines += [
        "",
        f"## Daily Health Log (last {days} days, newest first)",
        "date        | hrv   | rhr | hr_avg | sleep_hrs",
        "------------|-------|-----|--------|----------",
    ]
    for r in daily_rows:
        lines.append(
            f"{r['date']} | {str(r['hrv']).rjust(5)} | {str(r['rhr']).rjust(3)} "
            f"| {str(r['hr']).rjust(6)} | {r['sleep_hrs']}"
        )

    return {"context": "\n".join(lines), "days": days, "generated_at": datetime.now().isoformat()}


# ── Notes ───────────────────────────────────────────────────────────────────────

@app.get("/{user}/api/notes")
def get_notes(user: str):
    conn = get_db(user)
    row = conn.execute("SELECT value FROM meta WHERE key='personal_notes'").fetchone()
    conn.close()
    return {"notes": row["value"] if row else ""}


@app.post("/{user}/api/notes")
async def save_notes(user: str, payload: dict):
    notes = payload.get("notes", "")
    conn = get_db(user)
    conn.execute("INSERT OR REPLACE INTO meta VALUES('personal_notes', ?)", (notes,))
    conn.commit()
    conn.close()
    return {"status": "saved"}


# ── Shortcuts sync ──────────────────────────────────────────────────────────────

SHORTCUTS_TYPE_MAP = {
    "HeartRateVariability":  "hrv",
    "HeartRate":             "heart_rate",
    "RestingHeartRate":      "resting_heart_rate",
    "SleepAnalysis":         "sleep",
    "hrv":                   "hrv",
    "heart_rate":            "heart_rate",
    "resting_heart_rate":    "resting_heart_rate",
    "sleep":                 "sleep",
}

SHORTCUTS_SLEEP_MAP = {
    # HK identifier suffixes (after stripping HKCATEGORYVALUESLEEPANALYSIS)
    "INBED":             "in_bed",
    "ASLEEP":            "asleep",
    "ASLEEPUNSPECIFIED": "asleep",
    "AWAKE":             "awake",
    "ASLEEPCORE":        "core",
    "ASLEEPDEEP":        "deep",
    "ASLEEPREM":         "rem",
    # Human-readable strings that iOS Shortcuts sends
    "IN BED":            "in_bed",
    "ASLEEP (CORE)":     "core",
    "ASLEEP (DEEP)":     "deep",
    "ASLEEP (REM)":      "rem",
}


@app.get("/{user}/api/last-seen")
def last_seen(user: str):
    conn = get_db(user)
    rows = conn.execute(
        "SELECT type, MAX(start_date) as latest FROM records GROUP BY type"
    ).fetchall()
    conn.close()
    result = {r["type"]: r["latest"] for r in rows}
    dates = [v for v in result.values() if v]
    result["sync_from"] = min(dates) if dates else "2020-01-01 00:00:00 +0000"
    return result


@app.post("/{user}/api/ingest")
async def ingest(user: str, payload: dict):
    conn = get_db(user)
    records = payload.get("records", [])
    if not records:
        return {"inserted": 0, "skipped": 0}

    batch, skipped = [], 0
    for r in records:
        metric = SHORTCUTS_TYPE_MAP.get(r.get("type", ""))
        if not metric:
            skipped += 1
            continue

        start = r.get("startDate") or r.get("start_date", "")
        end   = r.get("endDate")   or r.get("end_date", "")
        source = r.get("source") or payload.get("source", "Shortcut")
        unit   = r.get("unit", "")
        raw_value = r.get("value")

        if metric == "sleep":
            sleep_stage = SHORTCUTS_SLEEP_MAP.get(
                str(raw_value).upper().replace("HKCATEGORYVALUESLEEPANALYSIS", ""),
                str(raw_value).lower() if raw_value else None,
            )
            value = None
        else:
            sleep_stage = None
            try:
                value = float(raw_value) if raw_value is not None else None
            except (ValueError, TypeError):
                value = None

        batch.append((metric, source, unit, value, sleep_stage, start, end))

    inserted = 0
    if batch:
        conn.executemany(
            "INSERT OR IGNORE INTO records(type,source,unit,value,sleep_stage,start_date,end_date) VALUES(?,?,?,?,?,?,?)",
            batch,
        )
        conn.commit()
        inserted = conn.execute("SELECT changes()").fetchone()[0]

    conn.close()
    return {"inserted": inserted, "skipped": skipped, "total_received": len(records)}


# ── Import (full XML re-parse) ──────────────────────────────────────────────────

@app.post("/{user}/api/import")
async def import_xml(user: str, file: UploadFile = File(...)):
    if user not in USERS:
        raise HTTPException(404, f"Unknown user '{user}'")
    if not file.filename or not file.filename.endswith(".xml"):
        raise HTTPException(400, "Only .xml files accepted")

    xml_path = os.path.join(BASE_DIR, f"{user}-export.xml")
    db_path  = USERS[user]
    with open(xml_path, "wb") as f:
        f.write(await file.read())

    proc = subprocess.Popen(
        [sys.executable, os.path.join(BASE_DIR, "parse.py"), xml_path, db_path],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )
    return {"status": "parsing_started", "pid": proc.pid,
            "message": f"Parser running in background. Check /{user}/api/meta in a few minutes."}


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("HEALTH_PORT", 8765))
    uvicorn.run("server:app", host="0.0.0.0", port=port, reload=False)
