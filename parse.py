#!/usr/bin/env python3
"""
Apple Health XML → SQLite parser (streaming, memory-efficient).
Extracts: sleep, HRV, heart rate, resting heart rate.
"""

import sqlite3
import xml.etree.ElementTree as ET
import sys
import os
from datetime import datetime

DB_PATH = os.path.join(os.path.dirname(__file__), "health.db")
XML_PATH = os.path.join(os.path.dirname(__file__), "export.xml")

TYPES = {
    "HKQuantityTypeIdentifierHeartRateVariabilitySDNN": "hrv",
    "HKQuantityTypeIdentifierHeartRate": "heart_rate",
    "HKQuantityTypeIdentifierRestingHeartRate": "resting_heart_rate",
    "HKCategoryTypeIdentifierSleepAnalysis": "sleep",
}

SLEEP_VALUES = {
    "HKCategoryValueSleepAnalysisInBed": "in_bed",
    "HKCategoryValueSleepAnalysisAsleepUnspecified": "asleep",
    "HKCategoryValueSleepAnalysisAwake": "awake",
    "HKCategoryValueSleepAnalysisAsleepCore": "core",
    "HKCategoryValueSleepAnalysisAsleepDeep": "deep",
    "HKCategoryValueSleepAnalysisAsleepREM": "rem",
}


def create_db(conn: sqlite3.Connection):
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS records (
            id          INTEGER PRIMARY KEY,
            type        TEXT NOT NULL,
            source      TEXT,
            unit        TEXT,
            value       REAL,
            sleep_stage TEXT,
            start_date  TEXT NOT NULL,
            end_date    TEXT NOT NULL,
            duration_min REAL GENERATED ALWAYS AS (
                (julianday(end_date) - julianday(start_date)) * 1440
            ) STORED
        );

        CREATE UNIQUE INDEX IF NOT EXISTS idx_dedup ON records(type, source, start_date, end_date);
        CREATE INDEX IF NOT EXISTS idx_type_start ON records(type, start_date);
        CREATE INDEX IF NOT EXISTS idx_start ON records(start_date);

        CREATE TABLE IF NOT EXISTS meta (
            key   TEXT PRIMARY KEY,
            value TEXT
        );
    """)
    conn.commit()


def parse(xml_path: str = XML_PATH, db_path: str = DB_PATH):
    print(f"Parsing {xml_path} → {db_path}")
    conn = sqlite3.connect(db_path)
    create_db(conn)

    # Clear existing data for a clean re-import
    conn.execute("DELETE FROM records")
    conn.execute("DELETE FROM meta")
    conn.commit()

    batch = []
    total = 0
    skipped_types = {}

    context = ET.iterparse(xml_path, events=("start",))

    for event, elem in context:
        if elem.tag != "Record":
            elem.clear()
            continue

        rec_type = elem.get("type", "")
        metric = TYPES.get(rec_type)

        if metric is None:
            skipped_types[rec_type] = skipped_types.get(rec_type, 0) + 1
            elem.clear()
            continue

        value_str = elem.get("value")
        sleep_stage = None

        if metric == "sleep":
            sleep_stage = SLEEP_VALUES.get(value_str, value_str)
            value = None
        else:
            try:
                value = float(value_str) if value_str else None
            except ValueError:
                value = None

        start = elem.get("startDate", "")
        end = elem.get("endDate", "")
        source = elem.get("sourceName", "")
        unit = elem.get("unit", "")

        # Normalize date strings: "2023-07-31 20:15:56 +0200" → "2023-07-31T20:15:56+02:00" (ISO)
        # Keep as-is for SQLite; we'll normalize in the server layer

        batch.append((metric, source, unit, value, sleep_stage, start, end))

        if len(batch) >= 5000:
            conn.executemany(
                "INSERT INTO records(type,source,unit,value,sleep_stage,start_date,end_date) VALUES(?,?,?,?,?,?,?)",
                batch,
            )
            conn.commit()
            total += len(batch)
            batch.clear()
            print(f"\r  {total:,} records imported...", end="", flush=True)

        elem.clear()

    if batch:
        conn.executemany(
            "INSERT INTO records(type,source,unit,value,sleep_stage,start_date,end_date) VALUES(?,?,?,?,?,?,?)",
            batch,
        )
        conn.commit()
        total += len(batch)

    # Store import metadata
    conn.execute("INSERT OR REPLACE INTO meta VALUES('imported_at', ?)", (datetime.now().isoformat(),))
    conn.execute("INSERT OR REPLACE INTO meta VALUES('total_records', ?)", (str(total),))
    conn.commit()
    conn.close()

    print(f"\n\nDone! Imported {total:,} records.")
    print("\nSkipped types (not tracked):")
    for t, n in sorted(skipped_types.items(), key=lambda x: -x[1])[:10]:
        print(f"  {n:>8,}  {t}")


if __name__ == "__main__":
    xml = sys.argv[1] if len(sys.argv) > 1 else XML_PATH
    db = sys.argv[2] if len(sys.argv) > 2 else DB_PATH
    parse(xml, db)
