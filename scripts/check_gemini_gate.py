#!/usr/bin/env python3
"""Check whether the cloud Gemini summarization task ran within N hours.

Reads ``meta('gemini_task_last_run')`` from ``origin/data`` (meta shard) using
only Python stdlib + ``git`` + ``openssl`` so the scheduled GitHub Actions job
can decide whether to skip DeepSeek fallback *before* installing pip packages,
ffmpeg, or downloading ASR/OCR models.

Fail-open policy: if the data branch doesn't exist, decryption fails, the key
is absent, or the timestamp is invalid or older than ``--hours``, outputs
``should_run=true`` so the legacy DeepSeek workflow runs normally.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import os
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timezone


def _write_github_output(should_run: bool) -> None:
    val = "true" if should_run else "false"
    out_path = os.environ.get("GITHUB_OUTPUT", "").strip()
    if out_path:
        with open(out_path, "a", encoding="utf-8") as f:
            f.write(f"should_run={val}\n")


def _parse_utc(ts: str) -> datetime | None:
    s = ts.strip()
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _read_heartbeat_from_db(db_path: str) -> str | None:
    conn = sqlite3.connect(db_path)
    try:
        has_meta = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'"
        ).fetchone()
        if not has_meta:
            return None
        row = conn.execute(
            "SELECT value FROM meta WHERE key = 'gemini_task_last_run'"
        ).fetchone()
        return row[0] if row and row[0] else None
    finally:
        conn.close()


def _fetch_heartbeat_from_remote() -> str | None:
    stuid = (os.environ.get("STUID") or os.environ.get("StuId") or "").strip()
    uispsw = (os.environ.get("UISPSW") or os.environ.get("UISPsw") or "").strip()
    if not stuid or not uispsw:
        print("[Gate] Missing STUID/UISPSW — failing open (should_run=true).")
        return None

    fetch = subprocess.run(
        [
            "git",
            "fetch",
            "--depth=1",
            "origin",
            "+refs/heads/data:refs/remotes/origin/data",
        ],
        capture_output=True,
        text=True,
    )
    if fetch.returncode != 0:
        print("[Gate] No origin/data branch found — failing open (should_run=true).")
        return None

    show = subprocess.run(
        ["git", "show", "origin/data:data/shards/meta-0000.db.gz.enc"],
        capture_output=True,
    )
    if show.returncode != 0 or not show.stdout:
        print("[Gate] No meta-0000.db.gz.enc on origin/data — failing open (should_run=true).")
        return None

    password = hashlib.sha256(f"ICSv2:{stuid}:{uispsw}".encode("utf-8")).hexdigest()

    with tempfile.TemporaryDirectory() as tmpdir:
        enc_path = os.path.join(tmpdir, "meta.enc")
        gz_path = os.path.join(tmpdir, "meta.db.gz")
        db_path = os.path.join(tmpdir, "meta.db")

        with open(enc_path, "wb") as f:
            f.write(show.stdout)

        env = os.environ.copy()
        env["ICS_DEC_PW"] = password
        dec = subprocess.run(
            [
                "openssl",
                "enc",
                "-aes-256-cbc",
                "-d",
                "-pbkdf2",
                "-iter",
                "100000",
                "-md",
                "sha256",
                "-in",
                enc_path,
                "-out",
                gz_path,
                "-pass",
                "env:ICS_DEC_PW",
            ],
            env=env,
            capture_output=True,
        )
        if dec.returncode != 0:
            print("[Gate] OpenSSL decrypt failed — failing open (should_run=true).")
            return None

        with open(gz_path, "rb") as f:
            raw_db = gzip.decompress(f.read())
        with open(db_path, "wb") as f:
            f.write(raw_db)

        return _read_heartbeat_from_db(db_path)


def evaluate_gate(hours: float, meta_db: str | None = None) -> tuple[bool, str]:
    """Return ``(should_run_fallback, message)``."""
    try:
        raw_ts = (
            _read_heartbeat_from_db(meta_db)
            if meta_db
            else _fetch_heartbeat_from_remote()
        )
    except Exception as e:
        return True, f"[Gate] Error reading heartbeat ({type(e).__name__}: {e}) — running fallback."

    if not raw_ts:
        return True, "[Gate] No gemini_task_last_run recorded — running fallback."

    try:
        last_run = _parse_utc(raw_ts)
    except ValueError:
        last_run = None
    if last_run is None:
        return True, f"[Gate] Invalid gemini_task_last_run={raw_ts!r} — running fallback."

    now = datetime.now(timezone.utc)
    age_hours = (now - last_run).total_seconds() / 3600.0
    if -0.5 <= age_hours < hours:
        return (
            False,
            f"[Gate] Gemini task ran {age_hours:.2f}h ago ({raw_ts}, < {hours:g}h) — skipping scheduled check.",
        )
    return (
        True,
        f"[Gate] Gemini task last ran {age_hours:.2f}h ago ({raw_ts}, >= {hours:g}h) — running DeepSeek fallback.",
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Gate scheduled check.yml on Gemini 30h heartbeat."
    )
    parser.add_argument(
        "--hours",
        type=float,
        default=30.0,
        help="Freshness window in hours (default: 30)",
    )
    parser.add_argument(
        "--meta-db",
        default=None,
        help="Optional local sqlite DB path (for testing instead of fetching origin/data)",
    )
    args = parser.parse_args()

    should_run, msg = evaluate_gate(args.hours, meta_db=args.meta_db)
    print(msg, flush=True)
    _write_github_output(should_run)
    return 0


if __name__ == "__main__":
    sys.exit(main())
