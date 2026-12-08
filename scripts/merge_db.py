#!/usr/bin/env python3
"""Merge local DB into remote DB (additive-only).

Used at deploy time to safely combine results from concurrent workflow runs.
For each lecture row, fields only progress forward (null -> non-null).
"""

import os
import sqlite3
import sys
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.data.schema import (
    LECTURES_MIGRATION_COLUMNS,
    PPT_PAGES_MIGRATION_COLUMNS,
    SCHEMA_SQL,
)


def _parse_iso_ts(val: str | None) -> datetime | None:
    if not val:
        return None
    try:
        s = val.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def _is_newer_ts(candidate: str | None, existing: str | None) -> bool:
    if not candidate:
        return False
    if not existing:
        return True
    dt_cand = _parse_iso_ts(candidate)
    dt_exist = _parse_iso_ts(existing)
    if dt_cand is not None and dt_exist is not None:
        return dt_cand > dt_exist
    return candidate > existing


def _read_meta_map(conn: sqlite3.Connection, table_ref: str) -> dict[str, str]:
    rows = conn.execute(f"SELECT key, value FROM {table_ref}").fetchall()
    return {r[0]: r[1] for r in rows if r[0] is not None}


def _ensure_schema(conn: sqlite3.Connection):
    """Create tables and migration columns if missing in remote DB."""
    conn.executescript(SCHEMA_SQL)
    existing_lectures = {r[1] for r in conn.execute("PRAGMA table_info(lectures)")}
    for col, typedef in LECTURES_MIGRATION_COLUMNS:
        if col not in existing_lectures:
            conn.execute(f"ALTER TABLE lectures ADD COLUMN {col} {typedef}")

    existing_ppt = {r[1] for r in conn.execute("PRAGMA table_info(ppt_pages)")}
    for col, typedef in PPT_PAGES_MIGRATION_COLUMNS:
        if col not in existing_ppt:
            conn.execute(f"ALTER TABLE ppt_pages ADD COLUMN {col} {typedef}")


def _migrate_attached(conn: sqlite3.Connection, schema: str):
    """Bring an ATTACHed database up to the current column set.

    The merge below SELECTs migration columns (e.g. ``dhash``) from the
    local side; a local DB written by an older code version would make
    those statements crash with "no such column".  ALTER TABLE works on
    attached schemas, so pad the missing columns with NULLs first.
    """
    for table, cols in (
        ("lectures", LECTURES_MIGRATION_COLUMNS),
        ("ppt_pages", PPT_PAGES_MIGRATION_COLUMNS),
    ):
        existing = {
            r[1] for r in conn.execute(f"PRAGMA {schema}.table_info({table})")
        }
        if not existing:
            continue  # table absent entirely; nothing to pad
        for col, typedef in cols:
            if col not in existing:
                conn.execute(
                    f"ALTER TABLE {schema}.{table} ADD COLUMN {col} {typedef}"
                )


def merge(local_path: str, remote_path: str):
    """Merge local changes into remote DB.  Only adds/progresses, never deletes."""
    conn = sqlite3.connect(remote_path)
    _ensure_schema(conn)
    conn.execute("ATTACH DATABASE ? AS local", (local_path,))
    _migrate_attached(conn, "local")

    try:
        with conn:
            # 1) Courses: upsert
            conn.execute("""
                INSERT OR REPLACE INTO main.courses (course_id, title, teacher)
                SELECT course_id, title, teacher FROM local.courses
            """)

            # 2) Lectures: insert rows that only exist in local
            conn.execute("""
                INSERT OR IGNORE INTO main.lectures
                    (sub_id, course_id, sub_title, date, transcript, summary,
                     processed_at, emailed_at, error_msg, error_count, error_stage,
                     summary_model, gemini_summary, gemini_summary_model,
                     gemini_summary_at, transcribed_at, prompt_cache)
                SELECT sub_id, course_id, sub_title, date, transcript, summary,
                       processed_at, emailed_at, error_msg, error_count, error_stage,
                       summary_model, gemini_summary, gemini_summary_model,
                       gemini_summary_at, transcribed_at, prompt_cache
                FROM local.lectures
            """)

            # 3) Lectures: merge existing rows (progress forward only)
            #    - Progress fields: COALESCE(local, remote) — prefer non-null
            #    - Gemini & DeepSeek summaries live in independent columns
            #    - Error fields: clear if processed, otherwise keep the most info
            conn.execute("""
                UPDATE main.lectures SET
                    transcript           = COALESCE(l.transcript,           main.lectures.transcript),
                    summary              = COALESCE(l.summary,              main.lectures.summary),
                    summary_model        = COALESCE(l.summary_model,        main.lectures.summary_model),
                    gemini_summary       = COALESCE(l.gemini_summary,       main.lectures.gemini_summary),
                    gemini_summary_model = COALESCE(l.gemini_summary_model, main.lectures.gemini_summary_model),
                    gemini_summary_at    = COALESCE(l.gemini_summary_at,    main.lectures.gemini_summary_at),
                    transcribed_at       = COALESCE(l.transcribed_at,       main.lectures.transcribed_at),
                    prompt_cache = CASE
                        WHEN COALESCE(l.gemini_summary, main.lectures.gemini_summary) IS NOT NULL
                        THEN NULL
                        ELSE COALESCE(l.prompt_cache, main.lectures.prompt_cache)
                    END,
                    processed_at = COALESCE(l.processed_at, main.lectures.processed_at),
                    emailed_at   = COALESCE(l.emailed_at,   main.lectures.emailed_at),
                    error_msg = CASE
                        WHEN COALESCE(l.processed_at, main.lectures.processed_at) IS NOT NULL
                        THEN NULL
                        ELSE COALESCE(l.error_msg, main.lectures.error_msg)
                    END,
                    error_count = CASE
                        WHEN COALESCE(l.processed_at, main.lectures.processed_at) IS NOT NULL
                        THEN 0
                        ELSE MAX(COALESCE(l.error_count, 0), COALESCE(main.lectures.error_count, 0))
                    END,
                    error_stage = CASE
                        WHEN COALESCE(l.processed_at, main.lectures.processed_at) IS NOT NULL
                        THEN NULL
                        ELSE COALESCE(l.error_stage, main.lectures.error_stage)
                    END
                FROM local.lectures l
                WHERE main.lectures.sub_id = l.sub_id
            """)

            # 4) PPT pages: insert local-only rows.  Existing rows are left
            # untouched — as-is by design: a pre-existing bug left many rows
            # stuck at 'pending' that are really invalid/dedup results, and
            # "progressing" them here would resurrect that garbage.  If a
            # row is already in the remote DB, whatever wrote it owns it.
            conn.execute("""
                INSERT OR IGNORE INTO main.ppt_pages
                    (sub_id, page_num, created_sec, pptimgurl, text, ocr_status, ocr_at, dhash)
                SELECT sub_id, page_num, created_sec, pptimgurl, text, ocr_status, ocr_at, dhash
                FROM local.ppt_pages
            """)

            # 5) Meta: keep newest gemini_task_last_run heartbeat and newer
            #    course_ids snapshot (unless COURSE_IDS env overrides below).
            has_meta = conn.execute(
                "SELECT 1 FROM local.sqlite_master "
                "WHERE type='table' AND name='meta'"
            ).fetchone()
            if has_meta:
                local_meta = _read_meta_map(conn, "local.meta")
                main_meta = _read_meta_map(conn, "main.meta")

                local_hb = local_meta.get("gemini_task_last_run")
                main_hb = main_meta.get("gemini_task_last_run")
                if _is_newer_ts(local_hb, main_hb):
                    conn.execute(
                        "INSERT OR REPLACE INTO main.meta (key, value) "
                        "VALUES ('gemini_task_last_run', ?)",
                        (local_hb,),
                    )

                if "COURSE_IDS" not in os.environ:
                    local_synced = local_meta.get("course_ids_synced_at")
                    main_synced = main_meta.get("course_ids_synced_at")
                    if _is_newer_ts(local_synced, main_synced):
                        if "course_ids" in local_meta:
                            conn.execute(
                                "INSERT OR REPLACE INTO main.meta (key, value) "
                                "VALUES ('course_ids', ?)",
                                (local_meta["course_ids"],),
                            )
                        conn.execute(
                            "INSERT OR REPLACE INTO main.meta (key, value) "
                            "VALUES ('course_ids_synced_at', ?)",
                            (local_synced,),
                        )

            # 6) all_courses (catalog): upsert local rows into remote.  We take
            #    the side with the newer ``last_seen_at`` so a stale local crawl
            #    can't overwrite a fresher remote one.  We deliberately don't
            #    delete from remote — local's upsert_all_courses_for_term may
            #    have hard-deleted dropped courses for the term it crawled, but
            #    we can't tell here which terms were "intentionally crawled"
            #    vs. "stale snapshot".  Frontend filters on last_seen_at for
            #    freshness instead.
            #
            #    Guarded: workflows running against a pre-catalog local DB will
            #    lack the table entirely; in that case there's nothing to merge.
            has_all_courses = conn.execute(
                "SELECT 1 FROM local.sqlite_master "
                "WHERE type='table' AND name='all_courses'"
            ).fetchone()
            if has_all_courses:
                conn.execute("""
                    INSERT INTO main.all_courses
                        (course_id, term, title, teacher, dept, last_seen_at)
                    SELECT course_id, term, title, teacher, dept, last_seen_at
                    FROM local.all_courses
                    WHERE true
                    ON CONFLICT(course_id, term) DO UPDATE SET
                        title       = excluded.title,
                        teacher     = excluded.teacher,
                        dept        = excluded.dept,
                        last_seen_at = excluded.last_seen_at
                    WHERE excluded.last_seen_at > all_courses.last_seen_at
                """)

    finally:
        # Persist COURSE_IDS from the CI secret into the meta table so
        # the frontend can read the current subscription list from the
        # metadata shard without relying on localStorage alone.
        if "COURSE_IDS" in os.environ:
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) "
                "VALUES ('course_ids', ?)", (os.environ["COURSE_IDS"],),
            )
            conn.commit()

        try:
            conn.execute("DETACH DATABASE local")
        except sqlite3.Error:
            pass
        conn.close()


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(f"Usage: {sys.argv[0]} LOCAL_DB REMOTE_DB")
        print("Merges LOCAL_DB into REMOTE_DB (additive-only).")
        sys.exit(1)
    merge(sys.argv[1], sys.argv[2])
    print("Merge complete.")
