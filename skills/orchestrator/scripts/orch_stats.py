#!/usr/bin/env python3
"""Lightweight /tmp SQLite telemetry recorder & summary viewer for /agy and /gpt runs.

Stores only compact scalar metrics in /tmp/orch-metrics.sqlite (zero persistent home-disk bloat).
"""
import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

DB_PATH = Path(os.environ.get("ORCH_METRICS_DB", "/tmp/orch-metrics.sqlite"))

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts INTEGER NOT NULL,
    runner TEXT NOT NULL,
    model TEXT,
    effort_or_mode TEXT,
    exit_code INTEGER,
    status TEXT,
    session_id TEXT,
    resumed INTEGER DEFAULT 0,
    duration_seconds REAL,
    num_turns INTEGER,
    input_tokens INTEGER,
    cache_read_tokens INTEGER,
    output_tokens INTEGER,
    total_tokens INTEGER,
    worktree_used INTEGER DEFAULT 0,
    cwd TEXT
);
"""


def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=5.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(SCHEMA)
    return conn


def cmd_record(meta_path: str, runner: str, resumed: bool):
    data = json.loads(Path(meta_path).read_text(encoding="utf-8"))
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    in_tok = usage.get("input_tokens")
    cache_tok = usage.get("cache_read_tokens")
    out_tok = usage.get("output_tokens")
    tot_tok = usage.get("total_tokens") or data.get("tokens_used")
    duration = data.get("duration_seconds")
    try:
        duration = float(duration) if duration not in (None, "") else None
    except (TypeError, ValueError):
        duration = None
    turns = data.get("num_turns")
    try:
        turns = int(turns) if turns not in (None, "") else None
    except (TypeError, ValueError):
        turns = None

    with connect() as conn:
        conn.execute(
            """
            INSERT INTO runs (
                ts, runner, model, effort_or_mode, exit_code, status, session_id,
                resumed, duration_seconds, num_turns, input_tokens, cache_read_tokens,
                output_tokens, total_tokens, worktree_used, cwd
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(time.time()),
                runner,
                data.get("model"),
                data.get("mode") or data.get("effort"),
                data.get("exit"),
                data.get("status") or ("OK" if data.get("exit") == 0 else "ERROR"),
                data.get("conversation_id") or data.get("session_id") or "",
                1 if resumed else 0,
                duration,
                turns,
                in_tok,
                cache_tok,
                out_tok,
                tot_tok,
                1 if data.get("worktree_dir") else 0,
                data.get("cwd"),
            ),
        )


def cmd_summary(limit: int):
    if not DB_PATH.exists():
        print(f"No metrics yet at {DB_PATH}")
        return
    with connect() as conn:
        # agy and codex report cumulative token usage per session_id across resumes (take MAX);
        # claude -p --resume reports per-invocation incremental token usage (take SUM).
        rows = conn.execute(
            """
            WITH run_agg AS (
                SELECT runner,
                       COUNT(*) AS runs,
                       SUM(CASE WHEN exit_code=0 THEN 1 ELSE 0 END) AS ok,
                       SUM(resumed) AS resumed,
                       SUM(worktree_used) AS wt,
                       ROUND(COALESCE(SUM(duration_seconds), 0) / 60.0, 1) AS total_min
                FROM runs
                GROUP BY runner
            ),
            sess_tok AS (
                SELECT runner,
                       CASE WHEN session_id IS NOT NULL AND session_id != '' THEN session_id ELSE '__row_' || id END AS sid_key,
                       CASE WHEN runner = 'claude' THEN SUM(COALESCE(input_tokens, 0)) ELSE MAX(COALESCE(input_tokens, 0)) END AS in_tok,
                       CASE WHEN runner = 'claude' THEN SUM(COALESCE(cache_read_tokens, 0)) ELSE MAX(COALESCE(cache_read_tokens, 0)) END AS cache_tok,
                       CASE WHEN runner = 'claude' THEN SUM(COALESCE(output_tokens, 0)) ELSE MAX(COALESCE(output_tokens, 0)) END AS out_tok,
                       CASE WHEN runner = 'claude' THEN SUM(COALESCE(total_tokens, 0)) ELSE MAX(COALESCE(total_tokens, 0)) END AS tot_tok
                FROM runs
                GROUP BY runner, sid_key
            ),
            tok_agg AS (
                SELECT runner,
                       COUNT(*) AS sessions,
                       COALESCE(SUM(in_tok), 0) AS in_tok,
                       COALESCE(SUM(cache_tok), 0) AS cache_tok,
                       COALESCE(SUM(out_tok), 0) AS out_tok,
                       COALESCE(SUM(tot_tok), 0) AS tot_tok
                FROM sess_tok
                GROUP BY runner
            )
            SELECT r.runner, r.runs, t.sessions, r.ok, r.resumed, r.wt, r.total_min,
                   t.in_tok, t.cache_tok, t.out_tok, t.tot_tok
            FROM run_agg r
            JOIN tok_agg t ON t.runner = r.runner
            ORDER BY r.runner
            """
        ).fetchall()
        print(f"Metrics DB: {DB_PATH} ({DB_PATH.stat().st_size} bytes)")
        print(f"{'runner':8s} {'runs':>4s} {'sess':>4s} {'ok':>4s} {'resumed':>7s} {'wt':>4s} {'min':>6s} {'in_tok':>10s} {'cache_tok':>11s} {'out_tok':>9s} {'total_tok':>11s}")
        for r in rows:
            print(f"{r[0]:8s} {r[1]:4d} {r[2]:4d} {r[3]:4d} {r[4]:7d} {r[5]:4d} {r[6]:6.1f} {r[7]:10,d} {r[8]:11,d} {r[9]:9,d} {r[10]:11,d}")

        recent = conn.execute(
            """
            SELECT datetime(ts, 'unixepoch', 'localtime'), runner, model, effort_or_mode,
                   exit_code, resumed, ROUND(COALESCE(duration_seconds, 0), 1), COALESCE(total_tokens, 0), session_id
            FROM runs
            ORDER BY id DESC
            LIMIT ?
            """,
            (limit,),
        ).fetchall()
        if recent:
            print(f"\nRecent {len(recent)} runs:")
            for r in recent:
                print(f"  {r[0]} | {r[1]:6s} | {r[2] or '-':20s} | {r[3] or '-':18s} | rc={r[4]} | resume={r[5]} | {r[6]:5.1f}s | tok={r[7]:9,d} | {r[8][:12]}")


def main():
    parser = argparse.ArgumentParser(description="Orchestrator /tmp SQLite telemetry")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_rec = sub.add_parser("record")
    p_rec.add_argument("--meta", required=True)
    p_rec.add_argument("--runner", required=True, choices=["agy", "gpt", "claude"])
    p_rec.add_argument("--resumed", action="store_true")

    p_sum = sub.add_parser("summary")
    p_sum.add_argument("--limit", type=int, default=15)

    p_clr = sub.add_parser("clear")

    args = parser.parse_args()
    if args.cmd == "record":
        cmd_record(args.meta, args.runner, args.resumed)
    elif args.cmd == "summary":
        cmd_summary(args.limit)
    elif args.cmd == "clear":
        for suffix in ("", "-wal", "-shm"):
            Path(f"{DB_PATH}{suffix}").unlink(missing_ok=True)
        print(f"Cleared {DB_PATH}")


if __name__ == "__main__":
    main()
