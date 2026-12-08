#!/usr/bin/env python3
"""Send emails for all processed-but-unsent lectures (preferring Gemini summaries)."""

from __future__ import annotations

import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from src.api.emailer import Emailer
from src.data.database import Database
from src.runtime import config


def send_unsent(db_path: str) -> int:
    if not (config.SMTP_EMAIL and config.SMTP_PASSWORD and config.RECEIVER_EMAIL):
        print(
            "[Email] SMTP_EMAIL, SMTP_PASSWORD, or RECEIVER_EMAIL is missing.",
            file=sys.stderr,
        )
        return 1

    db = Database(db_path)
    unsent = db.get_unsent_lectures()
    if not unsent:
        print("[Email] No unsent lectures.")
        return 0

    items = []
    for row in unsent:
        summary = row.get("gemini_summary") or row.get("summary")
        if not summary:
            continue
        items.append(
            {
                "sub_id": row["sub_id"],
                "course_title": row["course_title"],
                "sub_title": row["sub_title"] or row["sub_id"],
                "date": row["date"] or "",
                "summary": summary,
            }
        )

    if not items:
        print("[Email] No unsent lectures with non-empty summaries.")
        return 0

    print(f"[Email] Sending {len(items)} unsent lecture(s)...")
    emailer = Emailer()
    if not emailer.send(items):
        print("[Email] Failed to send email.", file=sys.stderr)
        return 1

    db.mark_emailed_batch([item["sub_id"] for item in items])
    print(f"[Email] Marked {len(items)} lecture(s) as emailed.")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Send emails for processed but unsent lectures."
    )
    parser.add_argument(
        "--db",
        default=config.DB_PATH,
        help="Path to SQLite database (default: data/icourse.db)",
    )
    args = parser.parse_args()
    if not os.path.isfile(args.db):
        print(f"Database not found: {args.db}", file=sys.stderr)
        return 1
    return send_unsent(args.db)


if __name__ == "__main__":
    sys.exit(main())
