#!/usr/bin/env bash
set -euo pipefail

# Unified Antigravity CLI (agy) delegation wrapper.
# Features:
# - Uses --output-format json to extract conversation_id, clean response text, and usage stats.
# - Supports --conversation <id> for hot-session reuse (rejects mixing with new --worktree).
# - Auto-skips Java Quality Hook in plan mode; cleanly unsets inherited hook env vars.
# - Supports --worktree <name> for zero-friction ephemeral git worktree isolation (Option 3.B).
# - Records lightweight metrics to ${ORCH_METRICS_DB:-$HOME/.local/share/agent-orch/metrics.sqlite} and trims bulky raw logs on clean success.

WORKTREE_BIN="${HOME}/.agents/skills/orchestrator/scripts/worktree.sh"
STATS_BIN="${HOME}/.agents/skills/orchestrator/scripts/orch_stats.py"

model="gemini-4-neon-high"
mode="plan"
mode_explicit="0"
conversation_id=""
cwd_dir="$(pwd)"
out_dir=""
prompt_file=""
timeout_val=""
skip_hook="auto"
hook_files=""
hook_files_file=""
worktree_name=""
base_ref="HEAD"
keep_logs="0"
save_result=""

usage() {
  cat <<'EOF'
Usage: run_agy.sh [options] [--prompt-file <path>]
If --prompt-file is omitted, prompt is read from stdin.

Options:
  --model <id>              Model ID (default: gemini-4-neon-high)
  --mode <mode>             plan | accept-edits | auto (default: accept-edits with --worktree, inherited with --conversation, else plan)
  --conversation <id>       Resume an existing AGY conversation ID (cannot combine with --worktree)
  --cwd <dir>               Target working directory (default: current directory)
  --out-dir <dir>           Output artifact directory (default: mktemp in TMPDIR)
  --save-result <path>      Atomically copy result.txt to <path> only on exit=0 and non-empty output
  --prompt-file <path>      File containing delegation prompt
  --timeout <duration>      Optional --print-timeout value (default: none; e.g. 20m)
  --skip-java-hook          Disable Java Quality Hook for this run (default on in plan mode)
  --enable-java-hook        Force-enable Java Quality Hook for this run
  --hook-files <paths>      Comma/colon-separated Java files or dir prefixes to scope hook checks
  --hook-files-file <file>  File listing scoped Java paths (one per line)
  --worktree <name>         Create and run inside an ephemeral git worktree (Option 3.B)
  --base-ref <ref>          Base git ref for --worktree (default: HEAD)
  --keep-logs               Keep raw.json and stderr.log even on success
  -h, --help                Show this help
EOF
}

require_arg() {
  if [[ "$2" -lt 2 ]]; then
    echo "Missing value for option: $1" >&2
    exit 2
  fi
}

abspath() {
  python3 -c 'import os,sys; print(os.path.abspath(sys.argv[1]))' "$1"
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --model) require_arg "$1" "$#"; model="$2"; shift 2 ;;
    --mode) require_arg "$1" "$#"; mode="$2"; mode_explicit="1"; shift 2 ;;
    --conversation) require_arg "$1" "$#"; conversation_id="$2"; shift 2 ;;
    --cwd) require_arg "$1" "$#"; cwd_dir="$2"; shift 2 ;;
    --out-dir) require_arg "$1" "$#"; out_dir="$2"; shift 2 ;;
    --save-result) require_arg "$1" "$#"; save_result="$2"; shift 2 ;;
    --prompt-file) require_arg "$1" "$#"; prompt_file="$2"; shift 2 ;;
    --timeout) require_arg "$1" "$#"; timeout_val="$2"; shift 2 ;;
    --skip-java-hook) skip_hook="1"; shift ;;
    --enable-java-hook) skip_hook="0"; shift ;;
    --hook-files) require_arg "$1" "$#"; hook_files="$2"; shift 2 ;;
    --hook-files-file) require_arg "$1" "$#"; hook_files_file="$2"; shift 2 ;;
    --worktree) require_arg "$1" "$#"; worktree_name="$2"; shift 2 ;;
    --base-ref) require_arg "$1" "$#"; base_ref="$2"; shift 2 ;;
    --keep-logs) keep_logs="1"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -n "$conversation_id" && -n "$worktree_name" ]]; then
  echo "Cannot combine --conversation with --worktree; pass --cwd <existing_worktree_dir> when resuming." >&2
  exit 2
fi

if [[ -z "$out_dir" ]]; then
  out_dir="$(mktemp -d "${TMPDIR:-/tmp}/agy-delegate.XXXXXX")"
else
  mkdir -p "$out_dir"
fi
out_dir="$(abspath "$out_dir")"
if [[ -n "$save_result" ]]; then
  save_result="$(abspath "$save_result")"
fi

if [[ -n "$prompt_file" ]]; then
  if [[ ! -f "$prompt_file" ]]; then
    echo "Prompt file not found: $prompt_file" >&2
    exit 2
  fi
  prompt_path="$(abspath "$prompt_file")"
else
  prompt_path="$out_dir/prompt.txt"
  cat >"$prompt_path"
fi

if [[ ! -s "$prompt_path" ]]; then
  echo "Delegation prompt is empty." >&2
  exit 2
fi

if [[ -n "$hook_files_file" ]]; then
  if [[ ! -f "$hook_files_file" ]]; then
    echo "Hook files list not found: $hook_files_file" >&2
    exit 2
  fi
  hook_files_file="$(abspath "$hook_files_file")"
fi

run_cwd="$(abspath "$cwd_dir")"
if [[ ! -d "$run_cwd" ]]; then
  echo "Target --cwd directory does not exist: $run_cwd" >&2
  exit 2
fi

worktree_dir=""
worktree_branch=""
worktree_base_sha=""
if [[ -n "$worktree_name" ]]; then
  if [[ ! -x "$WORKTREE_BIN" ]]; then
    echo "Worktree helper not found or not executable: $WORKTREE_BIN" >&2
    exit 2
  fi
  wt_out="$("$WORKTREE_BIN" create --repo "$run_cwd" --name "$worktree_name" --base "$base_ref")"
  worktree_dir="$(printf '%s\n' "$wt_out" | sed -n 's/^worktree_dir=//p' | head -n1)"
  worktree_branch="$(printf '%s\n' "$wt_out" | sed -n 's/^worktree_branch=//p' | head -n1)"
  worktree_base_sha="$(printf '%s\n' "$wt_out" | sed -n 's/^base_sha=//p' | head -n1)"
  if [[ -z "$worktree_dir" || ! -d "$worktree_dir" ]]; then
    echo "Failed to create worktree: $wt_out" >&2
    exit 2
  fi
  run_cwd="$worktree_dir"
fi

# Resolve default mode when --mode was not explicitly passed:
# - Creating a fresh --worktree is always for edits -> default accept-edits (prevents accidental read-only plan trap).
# - Resuming --conversation inherits the last recorded mode from metrics DB if available, else stays safe plan.
if [[ "$mode_explicit" == "0" ]]; then
  if [[ -n "$worktree_name" ]]; then
    mode="accept-edits"
  elif [[ -n "$conversation_id" ]]; then
    prev_mode="$(python3 - "$conversation_id" <<'PY' 2>/dev/null || true
import os, sqlite3, sys
from pathlib import Path
env_db = os.environ.get("ORCH_METRICS_DB", "").strip()
db = Path(env_db) if env_db else (Path.home() / ".local/share/agent-orch/metrics.sqlite")
if not env_db and not db.exists() and Path("/tmp/orch-metrics.sqlite").is_file():
    db = Path("/tmp/orch-metrics.sqlite")
if db.is_file():
    conn = sqlite3.connect(str(db), timeout=2.0)
    row = conn.execute(
        "SELECT effort_or_mode FROM runs WHERE runner='agy' AND session_id=? ORDER BY id DESC LIMIT 1",
        (sys.argv[1],),
    ).fetchone()
    conn.close()
    if row and row[0] in ("plan", "accept-edits", "auto"):
        print(row[0])
PY
)"
    if [[ -n "$prev_mode" ]]; then
      mode="$prev_mode"
    fi
  fi
fi

# Auto-skip Java quality hook in plan (read-only) mode unless explicitly enabled.
if [[ "$skip_hook" == "auto" ]]; then
  if [[ "$mode" == "plan" ]]; then
    skip_hook="1"
  else
    skip_hook="0"
  fi
fi

# Inline short prompts to save a read_file turn; point to file for long prompts.
prompt_bytes="$(wc -c <"$prompt_path" | tr -d ' ')"
if (( prompt_bytes <= 3500 )); then
  effective_prompt="$(cat "$prompt_path")"
  if [[ "$effective_prompt" == /* ]]; then
    effective_prompt=$'请执行以下委派任务。\n\n'"$effective_prompt"
  fi
else
  effective_prompt="请执行以下委派任务。完整任务说明在文件 ${prompt_path} ，请先完整读取该文件再执行。"
fi

extra_args=()
[[ -n "$conversation_id" ]] && extra_args+=(--conversation "$conversation_id")
if [[ -n "$timeout_val" && "$timeout_val" != "0" && "$timeout_val" != "none" ]]; then
  extra_args+=(--print-timeout "$timeout_val")
fi

# Always reset inherited Java Hook env vars before applying explicit flags.
env_args=(-u SKIP_JAVA_QUALITY_HOOK -u JAVA_QUALITY_HOOK_FILES -u JAVA_QUALITY_HOOK_FILES_FILE)
[[ "$skip_hook" == "1" ]] && env_args+=(SKIP_JAVA_QUALITY_HOOK=1)
[[ -n "$hook_files" ]] && env_args+=(JAVA_QUALITY_HOOK_FILES="$hook_files")
[[ -n "$hook_files_file" ]] && env_args+=(JAVA_QUALITY_HOOK_FILES_FILE="$hook_files_file")

rc=0
start_ts="$(python3 -c 'import time; print(f"{time.monotonic():.3f}")')"
(
  cd "$run_cwd" || exit 2
  env ${env_args[@]+"${env_args[@]}"} agy \
    --model "$model" \
    --mode "$mode" \
    --output-format json \
    ${extra_args[@]+"${extra_args[@]}"} \
    --print "$effective_prompt" \
    >"$out_dir/raw.json" 2>"$out_dir/stderr.log"
) || rc=$?
end_ts="$(python3 -c 'import time; print(f"{time.monotonic():.3f}")')"

python3 - "$out_dir" "$rc" "$model" "$mode" "$run_cwd" "$worktree_dir" "$worktree_branch" "$worktree_base_sha" "$skip_hook" "$start_ts" "$end_ts" "$conversation_id" <<'PY'
import json
import sys
from pathlib import Path

out_dir = Path(sys.argv[1])
rc = int(sys.argv[2])
model = sys.argv[3]
mode = sys.argv[4]
run_cwd = sys.argv[5]
wt_dir = sys.argv[6]
wt_branch = sys.argv[7]
wt_base_sha = sys.argv[8]
skip_hook = sys.argv[9]
wall_duration = round(max(0.0, float(sys.argv[11]) - float(sys.argv[10])), 3)
input_conv_id = sys.argv[12]

if not wt_dir and (run_cwd.startswith("/tmp/agent-wt/") or run_cwd.startswith("/private/tmp/agent-wt/")):
    wt_dir = run_cwd

raw_path = out_dir / "raw.json"
raw_text = raw_path.read_text(encoding="utf-8", errors="replace") if raw_path.exists() else ""
stderr_path = out_dir / "stderr.log"
stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.exists() else ""

data = None
stripped = raw_text.strip()
if stripped:
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError:
        for line in reversed(stripped.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    data = json.loads(line)
                    break
                except json.JSONDecodeError:
                    continue

if isinstance(data, dict):
    conv_id = data.get("conversation_id") or input_conv_id
    status = data.get("status") or ("OK" if rc == 0 else "ERROR")
    response = data.get("response") or ""
    error_msg = data.get("error") or ""
    cumulative_duration = data.get("duration_seconds", "")
    num_turns = data.get("num_turns", "")
    finished_reason = data.get("finished_reason") or ""
    usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
else:
    conv_id = input_conv_id
    status = "OK" if rc == 0 else "ERROR"
    response = raw_text
    error_msg = ""
    cumulative_duration = ""
    num_turns = ""
    finished_reason = ""
    usage = {}

duration = wall_duration
total_tokens = usage.get("total_tokens")
if total_tokens is None and (usage.get("input_tokens") is not None or usage.get("output_tokens") is not None):
    total_tokens = int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0)

if not error_msg and rc != 0:
    err_lines = [ln.strip() for ln in stderr_text.splitlines() if ln.strip()]
    error_msg = err_lines[-1] if err_lines else ""

def classify_failure(exit_code, st, err_text, stderr_str, fin_reason):
    if exit_code == 0 and str(st).upper() not in ("ERROR", "FAILED", "TIMEOUT"):
        return "ok"
    hay = f"{err_text}\n{stderr_str}\n{fin_reason}".lower()
    if exit_code == 124 or any(k in hay for k in ("deadline exceeded", "timed out", "timeout", "print-timeout")):
        return "timeout"
    if any(k in hay for k in ("quota", "resource_exhausted", "rate limit", "rate_limit", "429", "capacity", "insufficient_quota", "usage limit", "credits")):
        return "quota"
    if any(k in hay for k in ("unexpected eof", "eof", "connection reset", "connection refused", "stream reading error", "broken pipe", "dial tcp", "tls", "502", "503", "504", "network")):
        return "network"
    return "error"

failure_kind = classify_failure(rc, status, error_msg, stderr_text, finished_reason)

result_path = out_dir / "result.txt"
result_path.write_text(response, encoding="utf-8")
result_bytes = result_path.stat().st_size

meta = {
    "exit": rc,
    "status": status,
    "failure_kind": failure_kind,
    "conversation_id": conv_id,
    "model": model,
    "mode": mode,
    "cwd": run_cwd,
    "worktree_dir": wt_dir,
    "worktree_branch": wt_branch,
    "base_sha": wt_base_sha,
    "skip_java_hook": skip_hook == "1",
    "duration_seconds": duration,
    "cumulative_duration_seconds": cumulative_duration,
    "num_turns": num_turns,
    "finished_reason": finished_reason,
    "usage": usage,
    "error": error_msg,
    "deliverable_id": os.environ.get("FLOW_DELIVERABLE_ID", "").strip() or None,
    "flow_stage": os.environ.get("FLOW_STAGE", "").strip() or None,
    "result_bytes": result_bytes,
    "result_dir": str(out_dir),
    "result_file": str(result_path),
}
(out_dir / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

def kv(k, v):
    if v is not None and v != "":
        print(f"{k}={v}")

kv("exit", rc)
kv("status", status)
kv("failure_kind", failure_kind)
kv("conversation_id", conv_id)
kv("model", model)
kv("mode", mode)
kv("cwd", run_cwd)
kv("worktree_dir", wt_dir)
kv("worktree_branch", wt_branch)
kv("base_sha", wt_base_sha)
kv("duration_seconds", duration)
kv("num_turns", num_turns)
kv("input_tokens", usage.get("input_tokens"))
kv("cache_read_tokens", usage.get("cache_read_tokens"))
kv("output_tokens", usage.get("output_tokens"))
kv("total_tokens", total_tokens)
kv("finished_reason", finished_reason)
kv("result_bytes", result_bytes)
kv("result_dir", out_dir)
kv("result_file", result_path)
if error_msg:
    kv("error", error_msg.splitlines()[0][:240])
PY

if [[ -f "$STATS_BIN" && -f "$out_dir/meta.json" ]]; then
  resumed_flag=()
  [[ -n "$conversation_id" ]] && resumed_flag=(--resumed)
  python3 "$STATS_BIN" record --meta "$out_dir/meta.json" --runner agy ${resumed_flag[@]+"${resumed_flag[@]}"} >/dev/null 2>&1 || true
fi

# Atomically persist result.txt to --save-result only on clean non-empty success.
if [[ -n "$save_result" && "$rc" -eq 0 && -s "$out_dir/result.txt" ]]; then
  save_dir="$(dirname "$save_result")"
  mkdir -p "$save_dir"
  save_tmp="$(mktemp "$save_dir/.save-result.XXXXXX")"
  if cp "$out_dir/result.txt" "$save_tmp" && mv -f "$save_tmp" "$save_result"; then
    echo "saved_result=$save_result"
  else
    rm -f "$save_tmp"
  fi
fi

# Only remove bulky raw logs when exit=0 AND result.txt is non-empty.
if [[ "$rc" -eq 0 && "$keep_logs" != "1" && -s "$out_dir/result.txt" ]]; then
  rm -f "$out_dir/raw.json" "$out_dir/stderr.log"
fi

exit "$rc"
