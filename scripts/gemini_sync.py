#!/usr/bin/env python3
"""Antigravity cloud automation helper for Gemini dual-summary sync.

Runs with Python stdlib + pre-installed ``cryptography`` (no extra pip install
needed inside Antigravity cloud VMs).

Subcommands:
    pull               Fetch & decrypt origin/data shards into <work-dir>/icourse.db
    list-pending       List lectures missing gemini_summary
    export-prompt      Export structured prompt file(s) for pending lecture(s)
    save-summary       Save one generated Gemini summary into the SQLite DB
    import-dir         Bulk-import <sub_id>.md summaries from a directory
    validate-summaries Validate generated markdown summaries before import/push
    push               Merge with latest origin/data, update heartbeat, re-shard & push
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from datetime import datetime, timezone

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO_ROOT)

from scripts import merge_db  # noqa: E402
from src.ai import bucketer  # noqa: E402
from src.ai.ppt_dedup import clean_ppt_text, dedup_text_subset  # noqa: E402
from src.ai.prompts import SYSTEM_PROMPT  # noqa: E402
from src.data.crypto_box import derive_new_password  # noqa: E402
from src.data.database import Database  # noqa: E402
from src.data.sharder import (  # noqa: E402
    INDEX_FILENAME,
    SHARDS_DIR,
    load_index,
    reassemble_database,
    shard_database,
)

MIN_SUMMARY_CHARS = 200
SPARSE_OCR_MAX_PAGES = 5
SPARSE_OCR_MAX_CHARS = 1500

_PREAMBLE_RE = re.compile(
    r"^\s*(好的|没问题|当然|非常乐意|以下是|下面为您|为您整理|这是为您|好的，|没问题，)"
)
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def _utc_now() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="seconds")
        .replace("+00:00", "Z")
    )


def _password() -> str:
    stuid = (os.environ.get("STUID") or os.environ.get("StuId") or "").strip()
    uispsw = (os.environ.get("UISPSW") or os.environ.get("UISPsw") or "").strip()
    if not stuid or not uispsw:
        raise SystemExit("error: STUID and UISPSW env vars are required")
    return derive_new_password(stuid, uispsw)


def _run_git(args: list[str], cwd: str = REPO_ROOT, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=check,
    )


def _ensure_gh_git_auth() -> None:
    """Ensure git credential helper is wired if ``gh`` is installed."""
    if shutil.which("gh"):
        subprocess.run(
            ["gh", "auth", "status"],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
        )


def _remote_url() -> str:
    res = _run_git(["config", "--get", "remote.origin.url"])
    return res.stdout.strip()


def _fetch_data_shards(dest_dir: str) -> str | None:
    """Fetch origin/data and write encrypted index + shards into dest_dir.

    Returns the fetched origin/data commit SHA, or None if origin/data absent.
    """
    _ensure_gh_git_auth()
    fetch = _run_git(
        ["fetch", "--depth=1", "origin", "+refs/heads/data:refs/remotes/origin/data"],
        check=False,
    )
    if fetch.returncode != 0:
        return None

    rev = _run_git(["rev-parse", "refs/remotes/origin/data"], check=False)
    if rev.returncode != 0:
        return None
    commit_sha = rev.stdout.strip()

    has_idx = _run_git(
        ["cat-file", "-e", "origin/data:data/icourse-index.enc"],
        check=False,
    )
    if has_idx.returncode != 0:
        return None

    shards_dir = os.path.join(dest_dir, SHARDS_DIR)
    os.makedirs(shards_dir, exist_ok=True)

    idx_bytes = subprocess.check_output(
        ["git", "show", "origin/data:data/icourse-index.enc"],
        cwd=REPO_ROOT,
    )
    with open(os.path.join(dest_dir, INDEX_FILENAME), "wb") as f:
        f.write(idx_bytes)

    tree_out = _run_git(
        ["ls-tree", "-r", "--name-only", "origin/data"],
    ).stdout.splitlines()
    for path in tree_out:
        if not path.startswith("data/shards/"):
            continue
        base = os.path.basename(path)
        blob = subprocess.check_output(
            ["git", "show", f"origin/data:{path}"],
            cwd=REPO_ROOT,
        )
        with open(os.path.join(shards_dir, base), "wb") as f:
            f.write(blob)

    return commit_sha


def _db_stats(db_path: str) -> dict:
    db = Database(db_path)
    try:
        conn = db.conn
        heartbeat = db.read_meta("gemini_task_last_run")
        row = conn.execute(
            """SELECT
                   COUNT(*) AS total,
                   SUM(CASE WHEN transcript IS NOT NULL AND trim(transcript) != '' THEN 1 ELSE 0 END) AS has_transcript,
                   SUM(CASE WHEN summary IS NOT NULL AND trim(summary) != '' THEN 1 ELSE 0 END) AS has_deepseek,
                   SUM(CASE WHEN gemini_summary IS NOT NULL AND trim(gemini_summary) != '' THEN 1 ELSE 0 END) AS has_gemini,
                   SUM(CASE WHEN transcript IS NOT NULL AND trim(transcript) != ''
                             AND (gemini_summary IS NULL OR trim(gemini_summary) = '') THEN 1 ELSE 0 END) AS pending_gemini
               FROM lectures"""
        ).fetchone()
        unsent = len(db.get_unsent_lectures())
        return {
            "gemini_task_last_run": heartbeat,
            "total_lectures": row["total"] or 0,
            "has_transcript": row["has_transcript"] or 0,
            "has_deepseek": row["has_deepseek"] or 0,
            "has_gemini": row["has_gemini"] or 0,
            "pending_gemini": row["pending_gemini"] or 0,
            "unsent_count": unsent,
        }
    finally:
        db.conn.close()


def _lecture_ppt_info(db: Database, sub_id: str) -> tuple[list[dict], int, int]:
    """Return ``(deduped_kept_pages, total_ppt_pages, cleaned_ppt_chars)``."""
    raw_done = db.get_done_ppt_pages(sub_id)
    total_ppt = db.count_total_ppt_pages(sub_id)
    kept_pages = dedup_text_subset(raw_done)
    ppt_chars = sum(
        len(clean_ppt_text(p.get("text") or "").strip())
        for p in kept_pages
    )
    return kept_pages, total_ppt, ppt_chars


def _build_prompt_payload(db: Database, lec: dict) -> tuple[str, dict]:
    sub_id = str(lec["sub_id"])
    course_title = lec.get("course_title") or lec.get("course_id") or ""
    teacher = lec.get("teacher") or ""
    sub_title = lec.get("sub_title") or sub_id
    date = lec.get("date") or ""
    transcript = lec.get("transcript") or ""
    deepseek_summary = (lec.get("summary") or "").strip()
    deepseek_model = lec.get("summary_model") or "deepseek"

    kept_pages, total_ppt, ppt_chars = _lecture_ppt_info(db, sub_id)
    done_ppt = len(kept_pages)
    ocr_sparse = done_ppt < SPARSE_OCR_MAX_PAGES or ppt_chars < SPARSE_OCR_MAX_CHARS

    if lec.get("prompt_cache") and lec["prompt_cache"].strip():
        primary_content = lec["prompt_cache"].strip()
        input_mode = "bucketed_cache"
    else:
        primary_content = bucketer.assemble_flat(transcript, kept_pages)
        input_mode = "flat"

    target_chars = max(1200, len(primary_content) // 7)

    meta = {
        "sub_id": sub_id,
        "course_id": str(lec["course_id"]),
        "course_title": course_title,
        "teacher": teacher,
        "sub_title": sub_title,
        "date": date,
        "input_mode": input_mode,
        "transcript_chars": len(transcript),
        "done_ppt_pages": done_ppt,
        "total_ppt_pages": total_ppt,
        "ppt_chars": ppt_chars,
        "ocr_sparse": ocr_sparse,
        "primary_chars": len(primary_content),
        "target_output_chars": target_chars,
        "has_deepseek_summary": bool(deepseek_summary),
    }

    sections = [
        "# 课程总结任务元数据",
        f"- sub_id: {sub_id}",
        f"- 课程名称: {course_title}",
        f"- 任课教师: {teacher}",
        f"- 课次标题: {sub_title}",
        f"- 上课日期: {date}",
        f"- 输入模式: {input_mode}",
        f"- 转录字符数: {len(transcript)}",
        f"- 有效 PPT 页数: {done_ppt}（总截图 {total_ppt} 页，清洗后文字 {ppt_chars} 字）",
        f"- OCR 是否缺失或稀疏: {'是' if ocr_sparse else '否'}",
        f"- 目标输出字数（约 1:7）: {target_chars}",
        "",
        "## 输出格式与风格硬性要求（摘要）",
        "- 直接输出正文，不要任何寒暄或大标题（禁止 `#` 和 `##`，仅允许 `###`、`####`、`#####`）。",
        "- 若课上提及作业、考试、签到、组队等关键事项，在最开头用 `### 课程事项提醒` 标出。",
        "- 以完整学术段落为主，适量使用列表（最多两级缩进）与表格；结合 PPT 修正录音同音字错误。",
        "- 所有数学公式/变量用 `$...$` 或 `$$...$$`，**LaTeX 公式内部严禁出现任何中文字符**。",
        "",
        "## 原始输入材料",
        "",
        primary_content,
    ]

    if not lec.get("prompt_cache") and deepseek_summary:
        ocr_note = (
            "**注意：本课次 PPT OCR 严重缺失或稀疏。**请以录音转录为主独立组织详尽笔记，"
            "同时可参考下方既有 DeepSeek 总结补充公式、专有名词和课件缺失细节（但请独立撰写、改进结构与表述，勿机械照搬）。"
            if ocr_sparse
            else "以下是该旧课次已有的 DeepSeek 总结（仅作辅助核对术语/OCR 缺漏之用，请基于原始材料独立撰写更优质的 Gemini 笔记）："
        )
        sections.extend(
            [
                "",
                "---",
                "",
                f"## 既有 DeepSeek 总结参考（{deepseek_model}）",
                "",
                ocr_note,
                "",
                deepseek_summary,
            ]
        )

    return "\n".join(sections), meta


def _strip_fenced_code_blocks(text: str) -> str:
    lines = text.splitlines()
    out = []
    in_fence = False
    for line in lines:
        stripped = line.lstrip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if not in_fence:
            out.append(line)
    return "\n".join(out)


def _validate_one(
    sub_id: str,
    md_path: str,
    transcript_len: int = 0,
) -> tuple[list[str], list[str], int]:
    """Return ``(errors, warnings, char_count)`` for one summary markdown file."""
    errors: list[str] = []
    warnings: list[str] = []

    if not os.path.isfile(md_path):
        return [f"{sub_id}: missing file {md_path}"], [], 0

    with open(md_path, "r", encoding="utf-8") as f:
        text = f.read().strip()

    n = len(text)
    if n < MIN_SUMMARY_CHARS:
        errors.append(f"{sub_id}: too short ({n} chars < {MIN_SUMMARY_CHARS})")
        return errors, warnings, n

    if transcript_len > 8000 and n < 500:
        errors.append(
            f"{sub_id}: too short for long transcript ({n} chars vs {transcript_len} transcript chars)"
        )
    elif transcript_len > 8000 and n < max(1200, transcript_len // 16):
        warnings.append(
            f"{sub_id}: shorter than expected ({n} chars vs {transcript_len} transcript chars)"
        )

    first_line = text.splitlines()[0].strip() if text.splitlines() else ""
    if _PREAMBLE_RE.match(first_line):
        errors.append(f"{sub_id}: conversational preamble on line 1 ({first_line[:30]!r})")

    no_code = _strip_fenced_code_blocks(text)
    for idx, line in enumerate(no_code.splitlines(), 1):
        if re.match(r"^#{1,2}(\s|$)", line):
            errors.append(f"{sub_id}: forbidden H1/H2 heading at line {idx} ({line[:40]!r})")
            break

    # Check LaTeX blocks for CJK characters
    for m in re.finditer(r"\$\$([\s\S]+?)\$\$", no_code):
        if _CJK_RE.search(m.group(1)):
            errors.append(f"{sub_id}: CJK characters inside $$...$$ block formula")
            break
    no_block_math = re.sub(r"\$\$([\s\S]+?)\$\$", " ", no_code)
    for m in re.finditer(r"(?<!\$)\$(?!\s|\$)([^$\n]+?)(?<!\s|\$)\$(?!\$)", no_block_math):
        if _CJK_RE.search(m.group(1)):
            errors.append(f"{sub_id}: CJK characters inside $...$ inline formula ({m.group(0)[:40]!r})")
            break

    return errors, warnings, n


# ── Subcommand handlers ───────────────────────────────────────────────────────


def cmd_pull(args: argparse.Namespace) -> int:
    work_dir = os.path.abspath(args.work_dir)
    sharded_dir = os.path.join(work_dir, "sharded")
    if os.path.exists(sharded_dir):
        shutil.rmtree(sharded_dir)
    os.makedirs(sharded_dir, exist_ok=True)

    commit_sha = _fetch_data_shards(sharded_dir)
    db_path = os.path.join(work_dir, "icourse.db")

    if commit_sha is None:
        if args.init_empty:
            db = Database(db_path)
            db.conn.close()
        else:
            print("error: origin/data has no sharded database", file=sys.stderr)
            return 1
    else:
        pw = _password()
        index = load_index(os.path.join(sharded_dir, INDEX_FILENAME), pw)
        reassemble_database(index, os.path.join(sharded_dir, SHARDS_DIR), db_path, pw)
        # Ensure new migration columns exist in the reassembled DB.
        db = Database(db_path)
        db.conn.close()

    stats = _db_stats(db_path)
    stats["db_path"] = db_path
    stats["data_commit"] = commit_sha

    if args.json:
        print(json.dumps(stats, ensure_ascii=False, indent=2))
    else:
        print(f"[Pull] Ready: {db_path} (data commit: {commit_sha})")
        print(
            f"[Pull] Last Gemini heartbeat: {stats['gemini_task_last_run'] or '(none)'}"
        )
        print(
            f"[Pull] Lectures: total={stats['total_lectures']}, "
            f"transcript={stats['has_transcript']}, "
            f"deepseek={stats['has_deepseek']}, "
            f"gemini={stats['has_gemini']}, "
            f"pending_gemini={stats['pending_gemini']}, "
            f"unsent_email={stats['unsent_count']}"
        )
    return 0


def cmd_list_pending(args: argparse.Namespace) -> int:
    db = Database(args.db)
    try:
        rows = db.get_pending_gemini_lectures()
        items = []
        for r in rows:
            sub_id = str(r["sub_id"])
            kept_pages, total_ppt, ppt_chars = _lecture_ppt_info(db, sub_id)
            done_ppt = len(kept_pages)
            ocr_sparse = done_ppt < SPARSE_OCR_MAX_PAGES or ppt_chars < SPARSE_OCR_MAX_CHARS
            items.append(
                {
                    "sub_id": sub_id,
                    "course_id": str(r["course_id"]),
                    "course_title": r.get("course_title") or "",
                    "teacher": r.get("teacher") or "",
                    "sub_title": r.get("sub_title") or "",
                    "date": r.get("date") or "",
                    "transcript_chars": len(r.get("transcript") or ""),
                    "done_ppt_pages": done_ppt,
                    "total_ppt_pages": total_ppt,
                    "ppt_chars": ppt_chars,
                    "ocr_sparse": ocr_sparse,
                    "has_prompt_cache": bool((r.get("prompt_cache") or "").strip()),
                    "has_deepseek_summary": bool((r.get("summary") or "").strip()),
                }
            )
    finally:
        db.conn.close()

    if args.json:
        print(json.dumps(items, ensure_ascii=False, indent=2))
    else:
        print(f"Pending Gemini summaries: {len(items)}")
        for it in items:
            flags = []
            if it["has_prompt_cache"]:
                flags.append("cached")
            if it["ocr_sparse"]:
                flags.append("ocr_sparse")
            if it["has_deepseek_summary"]:
                flags.append("has_ds")
            flag_str = f" [{', '.join(flags)}]" if flags else ""
            print(
                f"  {it['sub_id']} | {it['course_title']} | {it['sub_title']} | "
                f"tr={it['transcript_chars']} ppt={it['done_ppt_pages']}/{it['total_ppt_pages']} ({it['ppt_chars']}c)"
                f"{flag_str}"
            )
    return 0


def cmd_export_prompt(args: argparse.Namespace) -> int:
    db = Database(args.db)
    try:
        if args.sub_id:
            row = db.conn.execute(
                """SELECT l.*, c.title AS course_title, c.teacher
                   FROM lectures l
                   JOIN courses c ON l.course_id = c.course_id
                   WHERE l.sub_id = ?""",
                (str(args.sub_id),),
            ).fetchone()
            if not row:
                print(f"error: lecture sub_id={args.sub_id} not found", file=sys.stderr)
                return 1
            lec = dict(row)
            if not (lec.get("transcript") or "").strip():
                print(f"error: lecture sub_id={args.sub_id} has empty transcript", file=sys.stderr)
                return 1
            text, meta = _build_prompt_payload(db, lec)
            if args.out:
                os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
                with open(args.out, "w", encoding="utf-8") as f:
                    f.write(text)
                print(f"Exported prompt for {args.sub_id} -> {args.out} ({meta['primary_chars']} chars)")
            else:
                print(text)
            return 0

        if not args.all_pending_dir:
            print("error: provide either --sub-id or --all-pending-dir", file=sys.stderr)
            return 2

        out_dir = os.path.abspath(args.all_pending_dir)
        os.makedirs(out_dir, exist_ok=True)

        system_prompt_path = os.path.join(out_dir, "SYSTEM_PROMPT.txt")
        with open(system_prompt_path, "w", encoding="utf-8") as f:
            f.write(SYSTEM_PROMPT)

        pending = db.get_pending_gemini_lectures()
        manifest = []
        for lec in pending:
            sub_id = str(lec["sub_id"])
            text, meta = _build_prompt_payload(db, lec)
            prompt_file = os.path.join(out_dir, f"{sub_id}.txt")
            with open(prompt_file, "w", encoding="utf-8") as f:
                f.write(text)
            meta["prompt_file"] = prompt_file
            manifest.append(meta)

        manifest_path = os.path.join(out_dir, "manifest.json")
        with open(manifest_path, "w", encoding="utf-8") as f:
            json.dump(manifest, f, ensure_ascii=False, indent=2)

        print(
            f"[ExportPrompt] Exported {len(manifest)} pending prompt(s) to {out_dir}/ "
            f"(manifest: {manifest_path})"
        )
        return 0
    finally:
        db.conn.close()


def cmd_save_summary(args: argparse.Namespace) -> int:
    if not os.path.isfile(args.file):
        print(f"error: summary file not found: {args.file}", file=sys.stderr)
        return 1
    with open(args.file, "r", encoding="utf-8") as f:
        text = f.read().strip()
    if len(text) < MIN_SUMMARY_CHARS:
        print(
            f"error: summary too short ({len(text)} chars < {MIN_SUMMARY_CHARS})",
            file=sys.stderr,
        )
        return 1

    db = Database(args.db)
    try:
        lec = db.get_lecture(str(args.sub_id))
        if not lec:
            print(f"error: lecture sub_id={args.sub_id} not found", file=sys.stderr)
            return 1
        db.update_gemini_summary(str(args.sub_id), text, args.model)
        print(
            f"[Save] Saved Gemini summary for sub_id={args.sub_id} "
            f"({len(text)} chars, model={args.model})"
        )
        return 0
    finally:
        db.conn.close()


def cmd_import_dir(args: argparse.Namespace) -> int:
    summaries_dir = os.path.abspath(args.dir)
    if not os.path.isdir(summaries_dir):
        print(f"error: directory not found: {summaries_dir}", file=sys.stderr)
        return 1

    files = sorted(
        f for f in os.listdir(summaries_dir) if f.endswith(".md")
    )
    db = Database(args.db)
    imported = 0
    skipped = 0
    try:
        for fname in files:
            sub_id = os.path.splitext(fname)[0]
            fpath = os.path.join(summaries_dir, fname)
            lec = db.get_lecture(sub_id)
            if not lec:
                print(f"  [Skip] Unknown sub_id in DB: {fname}")
                skipped += 1
                continue
            with open(fpath, "r", encoding="utf-8") as f:
                text = f.read().strip()
            if len(text) < MIN_SUMMARY_CHARS:
                print(f"  [Skip] Too short ({len(text)} chars): {fname}")
                skipped += 1
                continue
            db.update_gemini_summary(sub_id, text, args.model)
            imported += 1
    finally:
        db.conn.close()

    print(f"[Import] Imported {imported} Gemini summaries, skipped {skipped}.")
    return 0 if imported > 0 or not files else 1


def cmd_validate_summaries(args: argparse.Namespace) -> int:
    summaries_dir = os.path.abspath(args.dir)
    if not os.path.isdir(summaries_dir):
        print(f"error: directory not found: {summaries_dir}", file=sys.stderr)
        return 1

    db = Database(args.db)
    try:
        transcript_lens = {
            str(r["sub_id"]): len(r["transcript"] or "")
            for r in db.conn.execute("SELECT sub_id, transcript FROM lectures").fetchall()
        }
        if args.expected_sub_ids:
            expected_ids = [
                s.strip() for s in args.expected_sub_ids.split(",") if s.strip()
            ]
        elif args.manifest:
            with open(args.manifest, "r", encoding="utf-8") as f:
                expected_ids = [str(it["sub_id"]) for it in json.load(f)]
        else:
            pending = db.get_pending_gemini_lectures()
            if pending:
                expected_ids = [str(r["sub_id"]) for r in pending]
            else:
                expected_ids = sorted(
                    os.path.splitext(f)[0]
                    for f in os.listdir(summaries_dir)
                    if f.endswith(".md")
                )
    finally:
        db.conn.close()

    if not expected_ids:
        print("[Validate] No summaries to validate.")
        return 0

    all_errors: list[str] = []
    all_warnings: list[str] = []
    total_chars = 0

    for sub_id in expected_ids:
        md_path = os.path.join(summaries_dir, f"{sub_id}.md")
        errs, warns, chars = _validate_one(
            sub_id, md_path, transcript_len=transcript_lens.get(sub_id, 0)
        )
        all_errors.extend(errs)
        all_warnings.extend(warns)
        total_chars += chars

    for w in all_warnings:
        print(f"  [WARN] {w}")
    for e in all_errors:
        print(f"  [ERR]  {e}")

    print(
        f"[Validate] Checked {len(expected_ids)} summary file(s), "
        f"total {total_chars} chars, {len(all_warnings)} warning(s), "
        f"{len(all_errors)} error(s)."
    )
    return 1 if all_errors else 0


def _merge_and_shard(local_db: str, work_tmp: str, password: str) -> tuple[str, dict, str | None]:
    """Merge local_db with fresh remote origin/data and produce encrypted shards."""
    remote_sharded = os.path.join(work_tmp, "remote_sharded")
    sharded_out = os.path.join(work_tmp, "sharded_out")
    os.makedirs(remote_sharded, exist_ok=True)
    os.makedirs(sharded_out, exist_ok=True)

    remote_sha = _fetch_data_shards(remote_sharded)
    if remote_sha is not None:
        remote_db = os.path.join(work_tmp, "remote.db")
        idx = load_index(os.path.join(remote_sharded, INDEX_FILENAME), password)
        reassemble_database(
            idx, os.path.join(remote_sharded, SHARDS_DIR), remote_db, password
        )
        merge_db.merge(local_db, remote_db)
        deploy_db = remote_db
    else:
        deploy_db = local_db

    index = shard_database(deploy_db, sharded_out, password)
    return sharded_out, index, remote_sha


def cmd_push(args: argparse.Namespace) -> int:
    if not os.path.isfile(args.db):
        print(f"error: database not found: {args.db}", file=sys.stderr)
        return 1

    pw = _password()
    db = Database(args.db)
    try:
        if not args.no_heartbeat:
            hb = _utc_now()
            db.write_meta("gemini_task_last_run", hb)
            print(f"[Push] Updated gemini_task_last_run = {hb}")
        unsent_count = len(db.get_unsent_lectures())
    finally:
        db.conn.close()

    print(f"unsent_count={unsent_count}")

    with tempfile.TemporaryDirectory() as work_tmp:
        sharded_out, index, remote_sha = _merge_and_shard(args.db, work_tmp, pw)

        # Stage into /tmp/db_deploy_gemini (or clean temp dir)
        deploy_dir = os.path.join(work_tmp, "db_deploy")
        deploy_shards = os.path.join(deploy_dir, "data", "shards")
        os.makedirs(deploy_shards, exist_ok=True)
        shutil.copy2(
            os.path.join(sharded_out, INDEX_FILENAME),
            os.path.join(deploy_dir, "data", INDEX_FILENAME),
        )
        for s in index.get("shards", []):
            shutil.copy2(
                os.path.join(sharded_out, SHARDS_DIR, s["name"]),
                os.path.join(deploy_shards, s["name"]),
            )

        if args.dry_run:
            print(
                f"[Push][DRY-RUN] Prepared {len(index.get('shards', []))} shard(s) "
                f"(base remote data SHA: {remote_sha}); skipping git push."
            )
            return 0

        # Check for concurrent updates to origin/data before pushing.
        ls_out = _run_git(["ls-remote", "origin", "refs/heads/data"], check=False)
        current_remote_sha = (
            ls_out.stdout.split()[0]
            if ls_out.returncode == 0 and ls_out.stdout.strip()
            else None
        )
        if remote_sha and current_remote_sha and current_remote_sha != remote_sha:
            print("[Push] origin/data moved during sharding; re-merging once...")
            work_tmp_2 = os.path.join(work_tmp, "retry")
            os.makedirs(work_tmp_2, exist_ok=True)
            sharded_out, index, _ = _merge_and_shard(args.db, work_tmp_2, pw)
            shutil.rmtree(deploy_dir)
            os.makedirs(deploy_shards, exist_ok=True)
            shutil.copy2(
                os.path.join(sharded_out, INDEX_FILENAME),
                os.path.join(deploy_dir, "data", INDEX_FILENAME),
            )
            for s in index.get("shards", []):
                shutil.copy2(
                    os.path.join(sharded_out, SHARDS_DIR, s["name"]),
                    os.path.join(deploy_shards, s["name"]),
                )

        remote_url = _remote_url()
        _run_git(["init", "-q"], cwd=deploy_dir)
        _run_git(["checkout", "-q", "-b", "data"], cwd=deploy_dir)
        _run_git(["config", "user.name", "antigravity-bot"], cwd=deploy_dir)
        _run_git(
            ["config", "user.email", "noreply@github.com"],
            cwd=deploy_dir,
        )
        _run_git(["add", "data/"], cwd=deploy_dir)
        _run_git(
            ["commit", "-q", "-m", "chore: update encrypted database (gemini summaries)"],
            cwd=deploy_dir,
        )
        _run_git(["remote", "add", "origin", remote_url], cwd=deploy_dir)
        _ensure_gh_git_auth()
        _run_git(["push", "--force", "origin", "data"], cwd=deploy_dir)
        print(
            f"[Push] Pushed {len(index.get('shards', []))} encrypted shard(s) to origin/data."
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Sync tool for cloud Gemini lecture summarization."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_pull = sub.add_parser("pull", help="Fetch and reassemble origin/data DB.")
    p_pull.add_argument("--work-dir", required=True, help="Output working directory.")
    p_pull.add_argument("--json", action="store_true", help="Print JSON summary.")
    p_pull.add_argument(
        "--init-empty",
        action="store_true",
        help="Initialize an empty DB if origin/data does not exist.",
    )
    p_pull.set_defaults(func=cmd_pull)

    p_list = sub.add_parser("list-pending", help="List lectures missing gemini_summary.")
    p_list.add_argument("--db", required=True, help="Path to SQLite DB.")
    p_list.add_argument("--json", action="store_true", help="Print JSON array.")
    p_list.set_defaults(func=cmd_list_pending)

    p_exp = sub.add_parser("export-prompt", help="Export prompt input(s) for lectures.")
    p_exp.add_argument("--db", required=True, help="Path to SQLite DB.")
    p_exp.add_argument("--sub-id", help="Export prompt for a single sub_id.")
    p_exp.add_argument("--out", help="Output file path when using --sub-id.")
    p_exp.add_argument(
        "--all-pending-dir",
        help="Directory to export all pending lectures + manifest.json.",
    )
    p_exp.set_defaults(func=cmd_export_prompt)

    p_save = sub.add_parser("save-summary", help="Save one Gemini summary markdown file.")
    p_save.add_argument("--db", required=True, help="Path to SQLite DB.")
    p_save.add_argument("--sub-id", required=True, help="Lecture sub_id.")
    p_save.add_argument("--file", required=True, help="Path to markdown summary file.")
    p_save.add_argument(
        "--model",
        default="gemini/hydrogen",
        help="Model identifier stored in gemini_summary_model.",
    )
    p_save.set_defaults(func=cmd_save_summary)

    p_imp = sub.add_parser("import-dir", help="Bulk import <sub_id>.md summaries.")
    p_imp.add_argument("--db", required=True, help="Path to SQLite DB.")
    p_imp.add_argument("--dir", required=True, help="Directory of <sub_id>.md files.")
    p_imp.add_argument(
        "--model",
        default="gemini/hydrogen",
        help="Model identifier stored in gemini_summary_model.",
    )
    p_imp.set_defaults(func=cmd_import_dir)

    p_val = sub.add_parser("validate-summaries", help="Validate generated summaries.")
    p_val.add_argument("--db", required=True, help="Path to SQLite DB.")
    p_val.add_argument("--dir", required=True, help="Directory of <sub_id>.md files.")
    p_val.add_argument("--manifest", help="Optional manifest.json path.")
    p_val.add_argument(
        "--expected-sub-ids",
        help="Optional comma-separated sub_ids to expect.",
    )
    p_val.set_defaults(func=cmd_validate_summaries)

    p_push = sub.add_parser(
        "push", help="Update heartbeat, merge with remote, re-shard, and push."
    )
    p_push.add_argument("--db", required=True, help="Path to SQLite DB.")
    p_push.add_argument(
        "--no-heartbeat",
        action="store_true",
        help="Skip updating meta('gemini_task_last_run').",
    )
    p_push.add_argument(
        "--dry-run",
        action="store_true",
        help="Merge and shard locally without pushing to origin/data.",
    )
    p_push.set_defaults(func=cmd_push)

    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
