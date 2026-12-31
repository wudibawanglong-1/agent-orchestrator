#!/usr/bin/env python3
"""Lightweight SQLite telemetry recorder & summary viewer for /agy and /gpt runs.

Persists compact scalar metrics to ${ORCH_METRICS_DB:-$HOME/.local/share/agent-orch/metrics.sqlite}
with a one-time safe copy from legacy /tmp/orch-metrics.sqlite if present.
"""
import argparse
import fcntl
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import time
from pathlib import Path
from typing import Optional

DEFAULT_DB_PATH = Path.home() / ".local/share/agent-orch/metrics.sqlite"
LEGACY_DB_PATH = Path("/tmp/orch-metrics.sqlite")
_ENV_DB = os.environ.get("ORCH_METRICS_DB", "").strip()
DB_PATH = Path(_ENV_DB).expanduser() if _ENV_DB else DEFAULT_DB_PATH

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
    cwd TEXT,
    tokens_is_delta INTEGER DEFAULT 0,
    deliverable_id TEXT,
    flow_stage TEXT
);
"""


def resolve_db_path(db_path: Optional[Path] = None) -> Path:
    if db_path is not None:
        return Path(db_path).expanduser()
    env_db = os.environ.get("ORCH_METRICS_DB", "").strip()
    if env_db:
        return Path(env_db).expanduser()
    return DB_PATH


def _opt_int(val) -> Optional[int]:
    if val in (None, ""):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def ensure_migrated(db_path: Optional[Path] = None) -> Path:
    """Create parent directory and perform a one-time locked copy from legacy /tmp DB."""
    target = resolve_db_path(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if (
        db_path is not None
        or os.environ.get("ORCH_METRICS_DB", "").strip()
        or target != DEFAULT_DB_PATH
        or target.exists()
        or not LEGACY_DB_PATH.is_file()
    ):
        return target
    lock_path = target.parent / ".migrate.lock"
    with lock_path.open("a+", encoding="utf-8") as lk:
        fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
        try:
            if target.exists() or not LEGACY_DB_PATH.is_file():
                return target
            fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=".metrics-migrate.", suffix=".sqlite")
            os.close(fd)
            tmp_path = Path(tmp_name)
            try:
                src = sqlite3.connect(str(LEGACY_DB_PATH), timeout=5.0)
                dst = sqlite3.connect(str(tmp_path), timeout=5.0)
                try:
                    src.backup(dst)
                finally:
                    dst.close()
                    src.close()
                os.replace(tmp_path, target)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                try:
                    shutil.copy2(LEGACY_DB_PATH, tmp_path)
                    os.replace(tmp_path, target)
                except Exception:
                    tmp_path.unlink(missing_ok=True)
        finally:
            fcntl.flock(lk.fileno(), fcntl.LOCK_UN)
    return target


def connect(db_path: Optional[Path] = None):
    target = ensure_migrated(db_path)
    conn = sqlite3.connect(str(target), timeout=5.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(SCHEMA)
    cols = {row[1] for row in conn.execute("PRAGMA table_info(runs)").fetchall()}
    if "tokens_is_delta" not in cols:
        conn.execute("ALTER TABLE runs ADD COLUMN tokens_is_delta INTEGER DEFAULT 0")
    if "deliverable_id" not in cols:
        conn.execute("ALTER TABLE runs ADD COLUMN deliverable_id TEXT")
    if "flow_stage" not in cols:
        conn.execute("ALTER TABLE runs ADD COLUMN flow_stage TEXT")
    return conn


def _prev_agy_cumulative(conn: sqlite3.Connection, session_id: str) -> tuple:
    """Return prior cumulative token totals for an AGY session across legacy + delta rows."""
    row = conn.execute(
        """
        SELECT
            COALESCE(MAX(CASE WHEN COALESCE(tokens_is_delta, 0) = 0 THEN COALESCE(input_tokens, 0) END), 0)
                + COALESCE(SUM(CASE WHEN tokens_is_delta = 1 THEN COALESCE(input_tokens, 0) ELSE 0 END), 0),
            COALESCE(MAX(CASE WHEN COALESCE(tokens_is_delta, 0) = 0 THEN COALESCE(cache_read_tokens, 0) END), 0)
                + COALESCE(SUM(CASE WHEN tokens_is_delta = 1 THEN COALESCE(cache_read_tokens, 0) ELSE 0 END), 0),
            COALESCE(MAX(CASE WHEN COALESCE(tokens_is_delta, 0) = 0 THEN COALESCE(output_tokens, 0) END), 0)
                + COALESCE(SUM(CASE WHEN tokens_is_delta = 1 THEN COALESCE(output_tokens, 0) ELSE 0 END), 0),
            COALESCE(MAX(CASE WHEN COALESCE(tokens_is_delta, 0) = 0 THEN COALESCE(total_tokens, 0) END), 0)
                + COALESCE(SUM(CASE WHEN tokens_is_delta = 1 THEN COALESCE(total_tokens, 0) ELSE 0 END), 0)
        FROM runs
        WHERE runner = 'agy' AND session_id = ?
        """,
        (session_id,),
    ).fetchone()
    return row if row else (0, 0, 0, 0)


def _delta_or_none(current: Optional[int], previous: int) -> Optional[int]:
    if current is None:
        return None
    return max(0, current - previous)


def cmd_record(meta_path: str, runner: str, resumed: bool, db_path: Optional[Path] = None):
    data = json.loads(Path(meta_path).read_text(encoding="utf-8"))
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
    in_tok = _opt_int(usage.get("input_tokens"))
    cache_tok = _opt_int(usage.get("cache_read_tokens"))
    out_tok = _opt_int(usage.get("output_tokens"))
    raw_tot = usage.get("total_tokens")
    if raw_tot is None:
        raw_tot = data.get("tokens_used")
    tot_tok = _opt_int(raw_tot)
    if tot_tok is None and (in_tok is not None or out_tok is not None):
        tot_tok = (in_tok or 0) + (out_tok or 0)

    duration = data.get("duration_seconds")
    try:
        duration = float(duration) if duration not in (None, "") else None
    except (TypeError, ValueError):
        duration = None
    turns = _opt_int(data.get("num_turns"))
    session_id = str(data.get("conversation_id") or data.get("session_id") or "").strip()
    tokens_is_delta = 1 if runner in ("agy", "claude") else 0
    deliverable_id = str(data.get("deliverable_id") or os.environ.get("FLOW_DELIVERABLE_ID") or "").strip() or None
    flow_stage = str(data.get("flow_stage") or os.environ.get("FLOW_STAGE") or "").strip() or None

    conn = connect(db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        if runner == "agy" and resumed and session_id:
            prev_in, prev_cache, prev_out, prev_tot = _prev_agy_cumulative(conn, session_id)
            in_tok = _delta_or_none(in_tok, prev_in)
            cache_tok = _delta_or_none(cache_tok, prev_cache)
            out_tok = _delta_or_none(out_tok, prev_out)
            tot_tok = _delta_or_none(tot_tok, prev_tot)

        conn.execute(
            """
            INSERT INTO runs (
                ts, runner, model, effort_or_mode, exit_code, status, session_id,
                resumed, duration_seconds, num_turns, input_tokens, cache_read_tokens,
                output_tokens, total_tokens, worktree_used, cwd, tokens_is_delta,
                deliverable_id, flow_stage
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(time.time()),
                runner,
                data.get("model"),
                data.get("mode") or data.get("effort"),
                data.get("exit"),
                data.get("status") or ("OK" if data.get("exit") == 0 else "ERROR"),
                session_id,
                1 if resumed else 0,
                duration,
                turns,
                in_tok,
                cache_tok,
                out_tok,
                tot_tok,
                1 if data.get("worktree_dir") else 0,
                data.get("cwd"),
                tokens_is_delta,
                deliverable_id,
                flow_stage,
            ),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def cmd_summary(limit: int, db_path: Optional[Path] = None):
    target = ensure_migrated(db_path)
    if not target.exists():
        print(f"No metrics yet at {target}")
        return
    with connect(target) as conn:
        # claude always reports per-invocation deltas (SUM even on legacy rows).
        # For all other runners (agy, gpt, etc.):
        # - rows with tokens_is_delta=0 and non-empty session_id report cumulative session totals (take MAX per session);
        # - rows with tokens_is_delta=1 report incremental deltas (SUM);
        # - rows with empty/NULL session_id get unique sid_key ('__row_' || id) so each row is summed individually.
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
                       CASE WHEN session_id IS NOT NULL AND TRIM(session_id) != '' THEN TRIM(session_id) ELSE '__row_' || id END AS sid_key,
                       CASE
                           WHEN runner = 'claude' THEN SUM(COALESCE(input_tokens, 0))
                           ELSE
                               COALESCE(MAX(CASE WHEN COALESCE(tokens_is_delta, 0) = 0 THEN COALESCE(input_tokens, 0) END), 0)
                               + COALESCE(SUM(CASE WHEN tokens_is_delta = 1 THEN COALESCE(input_tokens, 0) ELSE 0 END), 0)
                       END AS in_tok,
                       CASE
                           WHEN runner = 'claude' THEN SUM(COALESCE(cache_read_tokens, 0))
                           ELSE
                               COALESCE(MAX(CASE WHEN COALESCE(tokens_is_delta, 0) = 0 THEN COALESCE(cache_read_tokens, 0) END), 0)
                               + COALESCE(SUM(CASE WHEN tokens_is_delta = 1 THEN COALESCE(cache_read_tokens, 0) ELSE 0 END), 0)
                       END AS cache_tok,
                       CASE
                           WHEN runner = 'claude' THEN SUM(COALESCE(output_tokens, 0))
                           ELSE
                               COALESCE(MAX(CASE WHEN COALESCE(tokens_is_delta, 0) = 0 THEN COALESCE(output_tokens, 0) END), 0)
                               + COALESCE(SUM(CASE WHEN tokens_is_delta = 1 THEN COALESCE(output_tokens, 0) ELSE 0 END), 0)
                       END AS out_tok,
                       CASE
                           WHEN runner = 'claude' THEN SUM(COALESCE(total_tokens, 0))
                           ELSE
                               COALESCE(MAX(CASE WHEN COALESCE(tokens_is_delta, 0) = 0 THEN COALESCE(total_tokens, 0) END), 0)
                               + COALESCE(SUM(CASE WHEN tokens_is_delta = 1 THEN COALESCE(total_tokens, 0) ELSE 0 END), 0)
                       END AS tot_tok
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
        print(f"Metrics DB: {target} ({target.stat().st_size} bytes)")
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


def aggregate_deliverable(deliverable_id: str, db_path: Optional[Path] = None) -> dict:
    """Aggregate deduplicated tokens and execution duration for a single deliverable_id."""
    target = resolve_db_path(db_path)
    empty = {
        "deliverable_id": deliverable_id,
        "runs": 0,
        "sessions": 0,
        "ok_runs": 0,
        "failed_runs": 0,
        "duration_minutes": 0.0,
        "total_tokens": 0,
        "agy_tokens": 0,
        "gpt_tokens": 0,
        "carbon_tokens": 0,
    }
    if not target.is_file():
        return empty
    with connect(target) as conn:
        run_row = conn.execute(
            """
            SELECT COUNT(*),
                   COALESCE(SUM(CASE WHEN exit_code = 0 THEN 1 ELSE 0 END), 0),
                   COALESCE(SUM(CASE WHEN exit_code != 0 OR exit_code IS NULL THEN 1 ELSE 0 END), 0),
                   ROUND(COALESCE(SUM(duration_seconds), 0) / 60.0, 1)
            FROM runs
            WHERE deliverable_id = ?
            """,
            (deliverable_id,),
        ).fetchone()
        if not run_row or run_row[0] == 0:
            return empty

        sess_rows = conn.execute(
            """
            SELECT runner,
                   LOWER(COALESCE(MAX(model), '')) AS model_lc,
                   CASE WHEN session_id IS NOT NULL AND TRIM(session_id) != '' THEN TRIM(session_id) ELSE '__row_' || id END AS sid_key,
                   CASE
                       WHEN runner = 'claude' THEN SUM(COALESCE(total_tokens, 0))
                       ELSE
                           COALESCE(MAX(CASE WHEN COALESCE(tokens_is_delta, 0) = 0 THEN COALESCE(total_tokens, 0) END), 0)
                           + COALESCE(SUM(CASE WHEN tokens_is_delta = 1 THEN COALESCE(total_tokens, 0) ELSE 0 END), 0)
                   END AS tot_tok
            FROM runs
            WHERE deliverable_id = ?
            GROUP BY runner, sid_key
            """,
            (deliverable_id,),
        ).fetchall()

        tot_tok = sum(int(r[3] or 0) for r in sess_rows)
        agy_tok = sum(int(r[3] or 0) for r in sess_rows if r[0] == "agy")
        gpt_tok = sum(int(r[3] or 0) for r in sess_rows if r[0] == "gpt")
        carbon_tok = sum(int(r[3] or 0) for r in sess_rows if "carbon" in (r[1] or ""))
        return {
            "deliverable_id": deliverable_id,
            "runs": int(run_row[0]),
            "sessions": len(sess_rows),
            "ok_runs": int(run_row[1]),
            "failed_runs": int(run_row[2]),
            "duration_minutes": float(run_row[3] or 0.0),
            "total_tokens": tot_tok,
            "agy_tokens": agy_tok,
            "gpt_tokens": gpt_tok,
            "carbon_tokens": carbon_tok,
        }


def main():
    parser = argparse.ArgumentParser(description="Orchestrator /tmp SQLite telemetry")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_rec = sub.add_parser("record")
    p_rec.add_argument("--meta", required=True)
    p_rec.add_argument("--runner", required=True, choices=["agy", "gpt", "claude"])
    p_rec.add_argument("--resumed", action="store_true")

    p_sum = sub.add_parser("summary")
    p_sum.add_argument("--limit", type=int, default=15)

    p_del = sub.add_parser("deliverable")
    p_del.add_argument("deliverable_id")
    p_del.add_argument("--json", dest="as_json", action="store_true")

    p_clr = sub.add_parser("clear")

    args = parser.parse_args()
    if args.cmd == "record":
        cmd_record(args.meta, args.runner, args.resumed)
    elif args.cmd == "summary":
        cmd_summary(args.limit)
    elif args.cmd == "deliverable":
        agg = aggregate_deliverable(args.deliverable_id)
        if args.as_json:
            print(json.dumps(agg, ensure_ascii=False, indent=2))
        else:
            print(
                f"{agg['deliverable_id']}: runs={agg['runs']} (ok={agg['ok_runs']}, fail={agg['failed_runs']}) "
                f"min={agg['duration_minutes']:.1f} tok={agg['total_tokens']:,} "
                f"(agy={agg['agy_tokens']:,}, carbon={agg['carbon_tokens']:,}, gpt={agg['gpt_tokens']:,})"
            )
    elif args.cmd == "clear":
        target = resolve_db_path()
        for suffix in ("", "-wal", "-shm"):
            Path(f"{target}{suffix}").unlink(missing_ok=True)
        print(f"Cleared {target}")


if __name__ == "__main__":
    main()
