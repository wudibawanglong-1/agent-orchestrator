#!/usr/bin/env bash
set -euo pipefail

# Unified Codex CLI (codex exec) delegation wrapper.
# Features:
# - Extracts session_id and tokens_used from stderr.log for resume and cost tracking.
# - Supports --resume <session_id> via `codex exec resume` (rejects mixing with new --worktree).
# - Auto-skips Java Quality Hook in read-only sandbox; cleanly unsets inherited hook env vars.
# - Supports --worktree <name> for ephemeral git worktree isolation (Option 3.B).
# - Records lightweight metrics to ${ORCH_METRICS_DB:-$HOME/.local/share/agent-orch/metrics.sqlite} and trims bulky logs on clean success.

WORKTREE_BIN="${HOME}/.agents/skills/orchestrator/scripts/worktree.sh"
STATS_BIN="${HOME}/.agents/skills/orchestrator/scripts/orch_stats.py"

model="gpt-6.3-astra"
effort="medium"
sandbox="danger-full-access"
sandbox_explicit="0"
resume_id=""
cwd_dir="$(pwd)"
out_dir=""
prompt_file=""
timeout_val=""
idle_timeout_val="${GPT_IDLE_TIMEOUT:-15m}"
skip_hook="auto"
hook_files=""
hook_files_file=""
ephemeral="0"
skip_git_check="0"
worktree_name=""
base_ref="HEAD"
keep_logs="0"
save_result=""
profile="auto"
tag=""

usage() {
  cat <<'EOF'
Usage: run_gpt.sh [options] [--prompt-file <path>]
If --prompt-file is omitted, prompt is read from stdin.

Options:
  --model <id>              Model ID (default: gpt-6.3-astra)
  --effort <level>          low | medium | high | xhigh (default: medium)
  --sandbox <mode>          danger-full-access | workspace-write | read-only (default: danger-full-access)
  --resume <session_id>     Resume an existing Codex session ID (cannot combine with --worktree)
  --cwd <dir>               Target working directory (default: current directory)
  --out-dir <dir>           Output artifact directory (default: mktemp in TMPDIR)
  --save-result <path>      Atomically copy result.txt to <path> only on exit=0 and non-empty output
  --prompt-file <path>      File containing delegation prompt
  --timeout <duration>      Optional wall-clock timeout e.g. 20m, 1800s (default: none)
  --skip-java-hook          Disable Java Quality Hook (required for read-only / non-Java / review-only tasks)
  --enable-java-hook        Force-enable Java Quality Hook
  --hook-files <paths>      Comma/colon-separated Java files or dir prefixes to scope hook checks
  --hook-files-file <file>  File listing scoped Java paths (one per line)
  --ephemeral               Pass --ephemeral to codex exec
  --skip-git-repo-check     Pass --skip-git-repo-check to codex exec (auto-enabled outside git repos)
  --worktree <name>         Create and run inside an ephemeral git worktree (Option 3.B)
  --base-ref <ref>          Base git ref for --worktree (default: HEAD)
  --profile <name>          Codex Profile V2 name (default: exec-lean if present; pass 'none' to disable)
  --tag <name>              Optional telemetry tag (auto-detected from prompt if omitted: l1|l2|l3|review|general)
  --keep-logs               Keep stdout.log and stderr.log even on success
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
    --effort) require_arg "$1" "$#"; effort="$2"; shift 2 ;;
    --sandbox) require_arg "$1" "$#"; sandbox="$2"; sandbox_explicit="1"; shift 2 ;;
    --resume) require_arg "$1" "$#"; resume_id="$2"; shift 2 ;;
    --cwd) require_arg "$1" "$#"; cwd_dir="$2"; shift 2 ;;
    --out-dir) require_arg "$1" "$#"; out_dir="$2"; shift 2 ;;
    --save-result) require_arg "$1" "$#"; save_result="$2"; shift 2 ;;
    --prompt-file) require_arg "$1" "$#"; prompt_file="$2"; shift 2 ;;
    --timeout) require_arg "$1" "$#"; timeout_val="$2"; shift 2 ;;
    --skip-java-hook) skip_hook="1"; shift ;;
    --enable-java-hook) skip_hook="0"; shift ;;
    --hook-files) require_arg "$1" "$#"; hook_files="$2"; shift 2 ;;
    --hook-files-file) require_arg "$1" "$#"; hook_files_file="$2"; shift 2 ;;
    --ephemeral) ephemeral="1"; shift ;;
    --skip-git-repo-check) skip_git_check="1"; shift ;;
    --worktree) require_arg "$1" "$#"; worktree_name="$2"; shift 2 ;;
    --base-ref) require_arg "$1" "$#"; base_ref="$2"; shift 2 ;;
    --profile) require_arg "$1" "$#"; profile="$2"; shift 2 ;;
    --tag) require_arg "$1" "$#"; tag="$2"; shift 2 ;;
    --keep-logs) keep_logs="1"; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

if [[ -n "$resume_id" && -n "$worktree_name" ]]; then
  echo "Cannot combine --resume with --worktree; pass --cwd <existing_worktree_dir> when resuming." >&2
  exit 2
fi

if [[ -z "$out_dir" ]]; then
  out_dir="$(mktemp -d "${TMPDIR:-/tmp}/gpt-delegate.XXXXXX")"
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

# Auto-enable --skip-git-repo-check (and auto-skip Java hook) when cwd is outside any Git repository.
if ! git -C "$run_cwd" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  skip_git_check="1"
  if [[ "$skip_hook" == "auto" ]]; then
    skip_hook="1"
  fi
fi

# `codex exec resume` inherits original session sandbox and does not accept --sandbox.
effective_sandbox="$sandbox"
if [[ -n "$resume_id" ]]; then
  effective_sandbox="inherited"
fi

if [[ "$skip_hook" == "auto" ]]; then
  if [[ -z "$resume_id" && "$sandbox" == "read-only" ]]; then
    skip_hook="1"
  elif [[ -n "$resume_id" && "$sandbox_explicit" == "1" && "$sandbox" == "read-only" ]]; then
    skip_hook="1"
  else
    skip_hook="0"
  fi
fi

# Always reset inherited Java Hook env vars before applying explicit flags.
env_args=(-u SKIP_JAVA_QUALITY_HOOK -u JAVA_QUALITY_HOOK_FILES -u JAVA_QUALITY_HOOK_FILES_FILE)
[[ "$skip_hook" == "1" ]] && env_args+=(SKIP_JAVA_QUALITY_HOOK=1)
[[ -n "$hook_files" ]] && env_args+=(JAVA_QUALITY_HOOK_FILES="$hook_files")
[[ -n "$hook_files_file" ]] && env_args+=(JAVA_QUALITY_HOOK_FILES_FILE="$hook_files_file")

effective_profile=""
if [[ "$profile" == "auto" ]]; then
  if [[ -f "${CODEX_HOME:-$HOME/.codex}/exec-lean.config.toml" ]]; then
    effective_profile="exec-lean"
  fi
elif [[ "$profile" != "none" && -n "$profile" ]]; then
  effective_profile="$profile"
fi

cmd=(codex)
[[ -n "$effective_profile" ]] && cmd+=(-p "$effective_profile")
cmd+=(exec)
if [[ -n "$resume_id" ]]; then
  cmd+=(resume)
fi
cmd+=(-m "$model" -c "model_reasoning_effort=\"$effort\"")
if [[ -z "$resume_id" ]]; then
  cmd+=(--sandbox "$sandbox")
fi
[[ "$ephemeral" == "1" ]] && cmd+=(--ephemeral)
[[ "$skip_git_check" == "1" ]] && cmd+=(--skip-git-repo-check)
cmd+=(--output-last-message "$out_dir/result.txt")
if [[ -n "$resume_id" ]]; then
  cmd+=("$resume_id" -)
else
  cmd+=(-)
fi

parse_duration() {
  local flag="$1" raw="$2"
  if [[ -z "$raw" || "$raw" == "0" || "$raw" == "none" ]]; then
    echo ""
    return 0
  fi
  python3 - "$flag" "$raw" <<'PY'
import re, sys
flag, raw = sys.argv[1], sys.argv[2].strip().lower()
m = re.fullmatch(r"(\d+(?:\.\d+)?)(s|m|h)?", raw)
if not m:
    sys.stderr.write(f"Invalid {flag} duration: {raw}\n")
    sys.exit(2)
val = float(m.group(1))
unit = m.group(2) or "s"
mult = {"s": 1.0, "m": 60.0, "h": 3600.0}[unit]
sec = val * mult
print("" if sec <= 0 else sec)
PY
}

timeout_sec="$(parse_duration --timeout "$timeout_val")"
idle_timeout_sec="$(parse_duration GPT_IDLE_TIMEOUT "$idle_timeout_val")"

rc=0
start_ts="$(python3 -c 'import time; print(f"{time.monotonic():.3f}")')"
if [[ -n "$timeout_sec" || -n "$idle_timeout_sec" ]]; then
  python3 - "$run_cwd" "${timeout_sec:-0}" "${idle_timeout_sec:-0}" "$prompt_path" "$out_dir/stdout.log" "$out_dir/stderr.log" "$out_dir/result.txt" env ${env_args[@]+"${env_args[@]}"} "${cmd[@]}" <<'PY' || rc=$?
import os, signal, subprocess, sys, time

cwd = sys.argv[1]
wall_limit = float(sys.argv[2])
idle_limit = float(sys.argv[3])
stdin_p, stdout_p, stderr_p, result_p = sys.argv[4], sys.argv[5], sys.argv[6], sys.argv[7]
argv = sys.argv[8:]

def total_output_bytes():
    total = 0
    for p in (stdout_p, stderr_p, result_p):
        try:
            total += os.path.getsize(p)
        except OSError:
            pass
    return total

def terminate_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait()

timed_out_msg = ""
with open(stdin_p, "rb") as fin, open(stdout_p, "wb") as fout, open(stderr_p, "wb") as ferr:
    proc = subprocess.Popen(argv, cwd=cwd, stdin=fin, stdout=fout, stderr=ferr, start_new_session=True)
    started = time.monotonic()
    last_activity = started
    last_bytes = 0
    while True:
        code = proc.poll()
        if code is not None:
            sys.exit(code)
        now = time.monotonic()
        cur_bytes = total_output_bytes()
        if cur_bytes != last_bytes:
            last_bytes = cur_bytes
            last_activity = now
        if wall_limit > 0 and (now - started) >= wall_limit:
            terminate_group(proc)
            timed_out_msg = f"\nrun_gpt.sh: command timed out after {wall_limit:g}s\n"
            break
        if idle_limit > 0 and (now - last_activity) >= idle_limit:
            terminate_group(proc)
            timed_out_msg = f"\nrun_gpt.sh: command idle timed out after {idle_limit:g}s (no stdout/stderr/result growth)\n"
            break
        time.sleep(min(2.0, idle_limit / 4.0 if idle_limit > 0 else 2.0))
if timed_out_msg:
    with open(stderr_p, "ab") as ferr_append:
        ferr_append.write(timed_out_msg.encode("utf-8"))
    sys.exit(124)
PY
else
  (
    cd "$run_cwd" || exit 2
    env ${env_args[@]+"${env_args[@]}"} "${cmd[@]}" \
      >"$out_dir/stdout.log" 2>"$out_dir/stderr.log" <"$prompt_path"
  ) || rc=$?
fi
end_ts="$(python3 -c 'import time; print(f"{time.monotonic():.3f}")')"

python3 - "$out_dir" "$rc" "$model" "$effort" "$effective_sandbox" "$run_cwd" "$worktree_dir" "$worktree_branch" "$worktree_base_sha" "$skip_hook" "$resume_id" "$start_ts" "$end_ts" "$tag" "$prompt_path" <<'PY'
import json
import re
import sys
from pathlib import Path

out_dir = Path(sys.argv[1])
rc = int(sys.argv[2])
model = sys.argv[3]
effort = sys.argv[4]
sandbox = sys.argv[5]
run_cwd = sys.argv[6]
wt_dir = sys.argv[7]
wt_branch = sys.argv[8]
wt_base_sha = sys.argv[9]
skip_hook = sys.argv[10]
resume_id = sys.argv[11]
duration_seconds = round(max(0.0, float(sys.argv[13]) - float(sys.argv[12])), 3)
tag = re.sub(r"\s+", "-", sys.argv[14].strip())
if not tag:
    p_text = Path(sys.argv[15]).read_text(encoding="utf-8", errors="replace") if Path(sys.argv[15]).exists() else ""
    if "integration-test" in p_text:
        tag = "l1"
    elif "env-verify" in p_text:
        tag = "l2"
    elif "release-watch" in p_text:
        tag = "l3"
    elif re.search(r"code\s*review|审查", p_text, re.I):
        tag = "review"
    else:
        tag = "general"

if not wt_dir and (run_cwd.startswith("/tmp/agent-wt/") or run_cwd.startswith("/private/tmp/agent-wt/")):
    wt_dir = run_cwd

stderr_path = out_dir / "stderr.log"
stderr_text = stderr_path.read_text(encoding="utf-8", errors="replace") if stderr_path.exists() else ""

m_sid = re.search(r"session id:\s*([a-f0-9-]+)", stderr_text)
session_id = m_sid.group(1) if m_sid else resume_id

tok_matches = re.findall(r"tokens used\s*\n\s*([0-9,]+)", stderr_text)
tokens_used = tok_matches[-1].replace(",", "") if tok_matches else ""

result_path = out_dir / "result.txt"
result_bytes = result_path.stat().st_size if result_path.exists() else 0

stdout_path = out_dir / "stdout.log"
stdout_text = stdout_path.read_text(encoding="utf-8", errors="replace") if stdout_path.exists() else ""

error_msg = ""
if rc != 0:
    err_lines = [ln.strip() for ln in stderr_text.splitlines() if ln.strip() and not ln.strip().startswith("tokens used")]
    if err_lines:
        error_msg = err_lines[-1]
    elif stdout_text.strip():
        error_msg = stdout_text.strip().splitlines()[-1]

def classify_failure(exit_code, stderr_str, stdout_str):
    if exit_code == 0:
        return "ok"
    hay = f"{stderr_str}\n{stdout_str[-2000:]}".lower()
    if exit_code == 124 or any(k in hay for k in ("timed out", "timeout", "deadline exceeded")):
        return "timeout"
    if any(k in hay for k in ("quota", "rate limit", "rate_limit", "429", "insufficient_quota", "usage limit", "capacity", "credits")):
        return "quota"
    if any(k in hay for k in ("unexpected eof", "eof", "connection reset", "connection refused", "broken pipe", "stream", "tls", "502", "503", "504", "network", "dns")):
        return "network"
    return "error"

failure_kind = classify_failure(rc, stderr_text, stdout_text)

meta = {
    "exit": rc,
    "failure_kind": failure_kind,
    "session_id": session_id,
    "model": model,
    "effort": effort,
    "sandbox": sandbox,
    "cwd": run_cwd,
    "worktree_dir": wt_dir,
    "worktree_branch": wt_branch,
    "base_sha": wt_base_sha,
    "tag": tag,
    "skip_java_hook": skip_hook == "1",
    "duration_seconds": duration_seconds,
    "tokens_used": int(tokens_used) if tokens_used.isdigit() else None,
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
kv("failure_kind", failure_kind)
kv("session_id", session_id)
kv("model", model)
kv("effort", effort)
kv("sandbox", sandbox)
kv("cwd", run_cwd)
kv("worktree_dir", wt_dir)
kv("worktree_branch", wt_branch)
kv("base_sha", wt_base_sha)
kv("tag", tag)
kv("duration_seconds", duration_seconds)
kv("tokens_used", tokens_used)
kv("result_bytes", result_bytes)
kv("result_dir", out_dir)
kv("result_file", result_path)
if error_msg:
    kv("error", error_msg[:240])
PY

if [[ -f "$STATS_BIN" && -f "$out_dir/meta.json" ]]; then
  resumed_flag=()
  [[ -n "$resume_id" ]] && resumed_flag=(--resumed)
  python3 "$STATS_BIN" record --meta "$out_dir/meta.json" --runner gpt ${resumed_flag[@]+"${resumed_flag[@]}"} >/dev/null 2>&1 || true
fi

# Append lightweight single-line cost ledger for quick local token auditing.
if [[ -f "$out_dir/meta.json" ]]; then
  python3 - "$out_dir/meta.json" "$effective_profile" <<'PY' 2>/dev/null || true
import datetime, fcntl, json, os, pathlib, sys, tempfile
meta = json.loads(pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"))
profile = sys.argv[2] or "default"
ledger = pathlib.Path(os.environ.get("GPT_USAGE_LEDGER", "/tmp/gpt-usage.tsv"))
lock_path = pathlib.Path(f"{ledger}.lock")
old_hdr = "timestamp\tmodel\teffort\tprofile\tduration_s\ttokens_used\texit\tfailure_kind\tcwd"
new_hdr = f"{old_hdr}\ttag\tskip_java_hook"
ts = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
row = "\t".join(str(x).replace("\t", " ").replace("\n", " ") for x in (
    ts, meta.get("model", ""), meta.get("effort", ""), profile,
    meta.get("duration_seconds", ""), meta.get("tokens_used") or 0,
    meta.get("exit", ""), meta.get("failure_kind", ""), meta.get("cwd", ""),
    meta.get("tag", "general"), 1 if meta.get("skip_java_hook") else 0,
)) + "\n"
with lock_path.open("a+", encoding="utf-8") as lk:
    fcntl.flock(lk.fileno(), fcntl.LOCK_EX)
    try:
        if not ledger.exists() or ledger.stat().st_size == 0:
            ledger.write_text(new_hdr + "\n" + row, encoding="utf-8")
        else:
            lines = ledger.read_text(encoding="utf-8").splitlines()
            if lines and lines[0] == old_hdr:
                upgraded = [new_hdr]
                for ln in lines[1:]:
                    cols = ln.split("\t")
                    if len(cols) < 11:
                        cols.extend([""] * (11 - len(cols)))
                    upgraded.append("\t".join(cols))
                upgraded.append(row.rstrip("\n"))
                fd, tmp_name = tempfile.mkstemp(dir=str(ledger.parent), prefix=".gpt-usage.", suffix=".tmp")
                try:
                    with os.fdopen(fd, "w", encoding="utf-8") as tf:
                        tf.write("\n".join(upgraded) + "\n")
                    os.replace(tmp_name, ledger)
                except Exception:
                    if os.path.exists(tmp_name):
                        os.unlink(tmp_name)
                    raise
            else:
                with ledger.open("a", encoding="utf-8") as fh:
                    fh.write(row)
    finally:
        fcntl.flock(lk.fileno(), fcntl.LOCK_UN)
PY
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

# Only remove bulky stdout/stderr logs when exit=0 AND result.txt is non-empty.
if [[ "$rc" -eq 0 && "$keep_logs" != "1" && -s "$out_dir/result.txt" ]]; then
  rm -f "$out_dir/stdout.log" "$out_dir/stderr.log"
fi

exit "$rc"
