#!/usr/bin/env bash
set -euo pipefail

# Ephemeral Git Worktree Lifecycle Manager (Option 3.B)
# Fixed canonical base /tmp/agent-wt so metadata never drifts across differing TMPDIR values.
# Guarantees:
# - `remove` verifies wt/* branch ownership and repo registration BEFORE removing.
# - `prune` uses `git cherry` (cherry-pick aware) and only deletes landed orphan wt/* branches unless --force is given.
# - `land` acquires an atomic git lock, checks --untracked-files=all, surfaces staged untracked files,
#   guards against unintended multi-commit landings (with optional --squash), supports --expect-head,
#   checks rev-list exit status explicitly, distinguishes real conflicts (exit 3) from errors (exit 4),
#   and never auto-deletes worktree if push fails.

WT_BASE="/tmp/agent-wt"
META_DIR="${WT_BASE}/.meta"

usage() {
  cat <<'EOF'
Usage: worktree.sh <command> [options]

Commands:
  create  --repo <dir> --name <batch> [--base <ref>]
          Create an isolated ephemeral worktree & wt/<batch>-* branch.

  status  --worktree <wt_dir>
          Show branch, commits ahead of base, git status, and diff stat.

  land    --repo <dir> --worktree <wt_dir> --message "<commit msg>"
          [--expect-head <sha>] [--squash] [--push] [--allow-main] [--allow-untracked] [--keep-on-success]
          Commit uncommitted worktree changes (if any), serialize via git lock,
          cherry-pick onto main repo's current branch, optionally push, and
          auto-remove the ephemeral worktree & branch on clean success.
          --squash folds all commits in target_branch..HEAD plus working tree changes into a single
          commit using --message (cannot be combined with --expect-head).
          --allow-untracked exempts untracked main-repo files from the clean check
          (cherry-pick still refuses if it would overwrite one, exiting 4).
          A land lock left behind by a killed process is reclaimed automatically:
          dead holder pid, or no pid file and older than ORCH_LAND_LOCK_STALE_AGE (600s).
          Prints "Warning: batch base ... behind ..." when the batch was cut from an
          older tip than the target branch; informational only, never blocks.
          Exit codes: 0=ok/noop, 2=usage/guardrail, 3=merge conflict (aborted safely), 4=other git/push error.

  remove  --repo <dir> --worktree <wt_dir>
          Safely remove an orchestrator-owned wt/* worktree and delete its wt/* branch.

  list    --repo <dir>
          List active ephemeral wt/* worktrees for the repo.

  prune   --repo <dir> [--force]
          Prune stale git worktree metadata and already-landed orphan wt/* branches
          (patch-equivalent via `git cherry`, compatible with cherry-pick; unmerged wt/* branches
          are preserved unless --force is passed).
EOF
}

require_arg() {
  if [[ "$2" -lt 2 ]]; then
    echo "Missing value for option: $1" >&2
    exit 2
  fi
}

realpath_py() {
  python3 -c 'import os,sys; print(os.path.realpath(sys.argv[1]))' "$1"
}

sanitize_name() {
  printf '%s' "$1" | tr -cs 'A-Za-z0-9._-' '-' | sed 's/^-*//; s/-*$//' | cut -c1-48
}

branch_meta_file() {
  local safe_branch
  safe_branch="$(printf '%s' "$1" | tr '/' '__')"
  printf '%s/%s.json' "$META_DIR" "$safe_branch"
}

is_registered_worktree() {
  local repo_root="$1"
  local target_real="$2"
  git -C "$repo_root" worktree list --porcelain | python3 -c '
import os, sys
target = os.path.realpath(sys.argv[1])
found = False
for line in sys.stdin:
    if line.startswith("worktree "):
        p = os.path.realpath(line[len("worktree "):].strip())
        if p == target:
            found = True
            break
sys.exit(0 if found else 1)
' "$target_real"
}

is_branch_landed() {
  local repo_root="$1"
  local br="$2"
  local cherry_out
  if ! cherry_out="$(git -C "$repo_root" cherry HEAD "$br" 2>/dev/null)"; then
    return 1
  fi
  if printf '%s\n' "$cherry_out" | grep -q '^+ '; then
    return 1
  fi
  return 0
}

cmd="${1:-}"
if [[ -z "$cmd" || "$cmd" == "-h" || "$cmd" == "--help" ]]; then
  usage
  exit 0
fi
shift

case "$cmd" in
  create)
    repo_dir="$(pwd)"
    batch_name=""
    base_ref="HEAD"
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --repo) require_arg "$1" "$#"; repo_dir="$2"; shift 2 ;;
        --name) require_arg "$1" "$#"; batch_name="$2"; shift 2 ;;
        --base) require_arg "$1" "$#"; base_ref="$2"; shift 2 ;;
        *) echo "Unknown option for create: $1" >&2; exit 2 ;;
      esac
    done
    if [[ -z "$batch_name" ]]; then
      echo "--name is required for create" >&2
      exit 2
    fi

    repo_root="$(git -C "$repo_dir" rev-parse --show-toplevel)"
    repo_name="$(basename "$repo_root")"
    base_sha="$(git -C "$repo_root" rev-parse --verify "${base_ref}^{commit}")"
    safe_batch="$(sanitize_name "$batch_name")"
    stamp="$(date +%Y%m%d%H%M%S)"
    rand_hex="$(python3 -c 'import secrets; print(secrets.token_hex(2))')"

    wt_branch="wt/${safe_batch}-${stamp}-${rand_hex}"
    mkdir -p "$WT_BASE" "$META_DIR"
    wt_dir="${WT_BASE}/${repo_name}-${safe_batch}-${rand_hex}"

    git -C "$repo_root" worktree add -q -b "$wt_branch" "$wt_dir" "$base_sha"
    wt_dir_real="$(realpath_py "$wt_dir")"

    meta_file="$(branch_meta_file "$wt_branch")"
    python3 - "$meta_file" "$repo_root" "$wt_dir_real" "$wt_branch" "$base_sha" <<'PY'
import json, sys, time
from pathlib import Path
data = {
    "repo_root": sys.argv[2],
    "worktree_dir": sys.argv[3],
    "worktree_branch": sys.argv[4],
    "base_sha": sys.argv[5],
    "created_at": int(time.time()),
}
Path(sys.argv[1]).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
PY

    printf 'repo_root=%s\nbase_sha=%s\nworktree_dir=%s\nworktree_branch=%s\n' \
      "$repo_root" "$base_sha" "$wt_dir_real" "$wt_branch"
    ;;

  status)
    wt_dir=""
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --worktree) require_arg "$1" "$#"; wt_dir="$2"; shift 2 ;;
        *) echo "Unknown option for status: $1" >&2; exit 2 ;;
      esac
    done
    if [[ -z "$wt_dir" || ! -d "$wt_dir" ]]; then
      echo "Valid --worktree directory is required" >&2
      exit 2
    fi
    wt_dir_real="$(realpath_py "$wt_dir")"
    wt_branch="$(git -C "$wt_dir_real" symbolic-ref --short HEAD 2>/dev/null || echo detached)"
    meta_file="$(branch_meta_file "$wt_branch")"
    base_sha=""
    if [[ -f "$meta_file" ]]; then
      base_sha="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("base_sha",""))' "$meta_file")"
    fi
    printf 'worktree_dir=%s\nworktree_branch=%s\nbase_sha=%s\nhead_sha=%s\n' \
      "$wt_dir_real" "$wt_branch" "$base_sha" "$(git -C "$wt_dir_real" rev-parse HEAD)"
    if [[ -n "$base_sha" ]]; then
      echo "--- commits ---"
      git -C "$wt_dir_real" log --oneline "${base_sha}..HEAD" || true
    fi
    echo "--- status ---"
    git -C "$wt_dir_real" status --short --untracked-files=all
    echo "--- diff stat ---"
    if [[ -n "$base_sha" ]]; then
      git -C "$wt_dir_real" diff --stat "$base_sha"
    else
      git -C "$wt_dir_real" diff --stat
    fi
    ;;

  land)
    repo_dir="$(pwd)"
    wt_dir=""
    commit_msg=""
    expect_head=""
    do_squash="0"
    do_push="0"
    allow_main="0"
    allow_untracked="0"
    keep_on_success="0"
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --repo) require_arg "$1" "$#"; repo_dir="$2"; shift 2 ;;
        --worktree) require_arg "$1" "$#"; wt_dir="$2"; shift 2 ;;
        --message) require_arg "$1" "$#"; commit_msg="$2"; shift 2 ;;
        --expect-head) require_arg "$1" "$#"; expect_head="$2"; shift 2 ;;
        --squash) do_squash="1"; shift ;;
        --push) do_push="1"; shift ;;
        --allow-main) allow_main="1"; shift ;;
        --allow-untracked) allow_untracked="1"; shift ;;
        --keep-on-success) keep_on_success="1"; shift ;;
        *) echo "Unknown option for land: $1" >&2; exit 2 ;;
      esac
    done

    if [[ -z "$wt_dir" || ! -d "$wt_dir" ]]; then
      echo "Valid --worktree directory is required" >&2
      exit 2
    fi
    if [[ "$do_squash" == "1" && -n "$expect_head" ]]; then
      echo "--squash cannot be combined with --expect-head" >&2
      exit 2
    fi
    if [[ "$do_squash" == "1" && -z "$commit_msg" ]]; then
      echo "--message is required when using --squash" >&2
      exit 2
    fi

    repo_root="$(git -C "$repo_dir" rev-parse --show-toplevel)"
    repo_root_real="$(realpath_py "$repo_root")"
    wt_dir_real="$(realpath_py "$wt_dir")"
    if [[ "$wt_dir_real" == "$repo_root_real" ]]; then
      echo "Refusing to land main repository directory as worktree: $wt_dir_real" >&2
      exit 2
    fi
    if ! is_registered_worktree "$repo_root_real" "$wt_dir_real"; then
      echo "Directory is not a registered worktree of $repo_root_real: $wt_dir_real" >&2
      exit 2
    fi

    wt_branch="$(git -C "$wt_dir_real" symbolic-ref --short HEAD 2>/dev/null || true)"
    if [[ -z "$wt_branch" || "$wt_branch" != wt/* ]]; then
      echo "Refusing to land non-orchestrator branch (expected wt/*): ${wt_branch:-detached}" >&2
      exit 2
    fi

    target_branch="$(git -C "$repo_root_real" symbolic-ref --short HEAD 2>/dev/null || true)"
    if [[ -z "$target_branch" ]]; then
      echo "Main repo is in detached HEAD state: $repo_root_real" >&2
      exit 2
    fi
    if [[ "$allow_main" != "1" && ( "$target_branch" == "main" || "$target_branch" == "master" ) ]]; then
      echo "Refusing to land directly onto $target_branch (pass --allow-main to override)" >&2
      exit 2
    fi

    # Serialize concurrent `land` calls against the same git common dir using atomic mkdir lock.
    # The lock records holder pid + creation stamp so a lock left behind by a killed process is
    # reclaimed instead of making every later land wait out the full timeout.
    git_common_dir="$(git -C "$repo_root_real" rev-parse --path-format=absolute --git-common-dir)"
    lock_dir="${git_common_dir}/orch-land.lock"
    lock_wait_max="${ORCH_LAND_LOCK_WAIT:-120}"
    lock_stale_age="${ORCH_LAND_LOCK_STALE_AGE:-600}"
    waited=0

    # Returns 0 when the lock was freed (or a peer already swept it) and mkdir should be retried.
    reclaim_stale_lock() {
      local seen_pid="$1" seen_age="$2"
      local park="${lock_dir}.stale.$$" moved_pid
      if [[ -n "$seen_pid" ]] && kill -0 "$seen_pid" 2>/dev/null; then
        return 1                                    # holder still alive: never steal
      fi
      if [[ -z "$seen_pid" ]] && (( seen_age <= lock_stale_age )); then
        return 1                                    # creator mid-write: wait for its pid file
      fi
      # Atomic take-over: rename the lock aside, then confirm it is still the holder we judged
      # stale. A fresh lock created by a peer in between is put back untouched.
      if ! mv "$lock_dir" "$park" 2>/dev/null; then
        return 0
      fi
      moved_pid="$(cat "$park/pid" 2>/dev/null || true)"
      if [[ "$moved_pid" == "$seen_pid" ]]; then
        rm -rf "$park"
        echo "Reclaimed stale land lock (pid=${seen_pid:-unknown}, age=${seen_age}s): $lock_dir" >&2
      else
        mv "$park" "$lock_dir" 2>/dev/null || rm -rf "$park"
      fi
      return 0
    }

    while ! mkdir "$lock_dir" 2>/dev/null; do
      seen_pid="$(cat "$lock_dir/pid" 2>/dev/null || true)"
      seen_stamp="$(cat "$lock_dir/stamp" 2>/dev/null || true)"
      seen_age=""
      if [[ -n "$seen_stamp" ]]; then
        seen_age=$(( $(date +%s) - seen_stamp ))
      else
        # No stamp yet (crashed mid-creation) — fall back to the lock directory's mtime.
        seen_age="$(python3 -c 'import os,sys,time; print(max(0,int(time.time()-os.stat(sys.argv[1]).st_mtime)))' "$lock_dir" 2>/dev/null || true)"
      fi
      if [[ -z "$seen_age" ]]; then
        seen_age=0
      fi
      if reclaim_stale_lock "$seen_pid" "$seen_age"; then
        continue
      fi
      if (( waited >= lock_wait_max )); then
        echo "Timed out after ${waited}s waiting for land lock: $lock_dir" >&2
        if [[ -n "$seen_pid" ]] && kill -0 "$seen_pid" 2>/dev/null; then
          echo "Holder pid=${seen_pid} is still alive (age=${seen_age}s). Wait for it to finish before removing '$lock_dir'." >&2
        else
          echo "Lock state unclear (pid=${seen_pid:-unknown}, age=${seen_age}s). Inspect it, then remove manually if safe: rm -rf '$lock_dir'" >&2
        fi
        exit 4
      fi
      sleep 1
      waited=$((waited + 1))
    done
    printf '%s\n' "$$" > "$lock_dir/pid"
    date +%s > "$lock_dir/stamp"
    trap 'if [[ "$(cat "$lock_dir/pid" 2>/dev/null || true)" == "$$" ]]; then rm -rf "$lock_dir" 2>/dev/null || true; fi' EXIT

    # Require main repo to have no in-progress git operation (cherry-pick/merge/rebase/sequencer).
    repo_git_dir="$(git -C "$repo_root_real" rev-parse --path-format=absolute --git-dir)"
    if [[ -e "$repo_git_dir/CHERRY_PICK_HEAD" || -e "$repo_git_dir/MERGE_HEAD" || -e "$repo_git_dir/REBASE_HEAD" || -d "$repo_git_dir/sequencer" || -d "$repo_git_dir/rebase-merge" || -d "$repo_git_dir/rebase-apply" ]]; then
      echo "Main repo has an in-progress Git operation (merge/rebase/cherry-pick). Resolve it first." >&2
      exit 2
    fi

    # Require main repo working tree to be clean. Untracked files are included by default;
    # --allow-untracked exempts them (cherry-pick still refuses if it would overwrite one).
    if [[ "$allow_untracked" == "1" ]]; then
      main_dirty="$(git -C "$repo_root_real" status --porcelain --untracked-files=no)"
    else
      main_dirty="$(git -C "$repo_root_real" status --porcelain --untracked-files=all)"
    fi
    if [[ -n "$main_dirty" ]]; then
      echo "Main repo working tree is not clean (untracked files only? pass --allow-untracked to exempt them). Commit or stash changes first:" >&2
      printf '%s\n' "$main_dirty" | head -n 20 >&2
      exit 2
    fi

    meta_file="$(branch_meta_file "$wt_branch")"
    if [[ -f "$meta_file" ]]; then
      base_sha="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("base_sha",""))' "$meta_file")"
    else
      base_sha="$(git -C "$repo_root_real" merge-base "$target_branch" "$wt_branch")"
    fi
    if [[ -z "$base_sha" ]]; then
      echo "Unable to determine base commit for $wt_branch" >&2
      exit 4
    fi

    # Informational only: the batch may have been cut from an older tip than the target branch
    # now is (another batch landed meanwhile). Surface it before replaying a stale diff.
    target_head="$(git -C "$repo_root_real" rev-parse "$target_branch" 2>/dev/null || true)"
    if [[ -n "$target_head" && "$base_sha" != "$target_head" ]]; then
      drift_count="$(git -C "$repo_root_real" rev-list --count "${base_sha}..${target_head}" 2>/dev/null || echo '?')"
      echo "Warning: batch base ${base_sha:0:10} is behind ${target_branch} ${target_head:0:10} by ${drift_count} commit(s); replaying onto the newer tip. Do not run parallel batches over the same files." >&2
    fi

    # Stage & commit any remaining working tree changes inside the worktree (or --squash all commits + dirty changes).
    wt_dirty="$(git -C "$wt_dir_real" status --porcelain --untracked-files=all)"
    pre_existing_count="$(git -C "$wt_dir_real" rev-list --count "${target_branch}..HEAD" 2>/dev/null || echo 0)"
    untracked_files="$(git -C "$wt_dir_real" ls-files --others --exclude-standard)"

    if [[ "$do_squash" == "1" ]]; then
      pre_merges="$(git -C "$wt_dir_real" rev-list --merges "${target_branch}..HEAD")"
      if [[ -n "$pre_merges" ]]; then
        echo "Refusing to --squash range containing merge commits: $(printf '%s' "$pre_merges" | paste -sd ',' -)" >&2
        exit 2
      fi
      if (( pre_existing_count > 0 )) || [[ -n "$wt_dirty" ]]; then
        if [[ -n "$untracked_files" ]]; then
          ut_count="$(printf '%s\n' "$untracked_files" | wc -l | tr -d ' ')"
          echo "Info: staging ${ut_count} untracked file(s) from worktree:" >&2
          printf '%s\n' "$untracked_files" | head -n 20 | sed 's/^/  + /' >&2
          if (( ut_count > 20 )); then
            echo "  ... and $((ut_count - 20)) more" >&2
          fi
        fi
        if (( pre_existing_count > 0 )); then
          squash_base="$(git -C "$wt_dir_real" merge-base "$target_branch" HEAD)"
          git -C "$wt_dir_real" reset --soft "$squash_base"
        fi
        git -C "$wt_dir_real" add -A
        if ! git -C "$wt_dir_real" diff --cached --quiet; then
          git -C "$wt_dir_real" commit -q -m "$commit_msg"
        fi
      fi
    elif [[ -n "$wt_dirty" ]]; then
      if [[ -n "$expect_head" ]]; then
        echo "Worktree has uncommitted changes while --expect-head was specified; commit verified state first." >&2
        exit 2
      fi
      if [[ -z "$commit_msg" ]]; then
        echo "--message is required when worktree has uncommitted changes" >&2
        exit 2
      fi
      if [[ -n "$untracked_files" ]]; then
        ut_count="$(printf '%s\n' "$untracked_files" | wc -l | tr -d ' ')"
        echo "Info: staging ${ut_count} untracked file(s) from worktree:" >&2
        printf '%s\n' "$untracked_files" | head -n 20 | sed 's/^/  + /' >&2
        if (( ut_count > 20 )); then
          echo "  ... and $((ut_count - 20)) more" >&2
        fi
      fi
      if (( pre_existing_count > 0 )); then
        echo "Warning: worktree already has ${pre_existing_count} commit(s) plus uncommitted changes; landing will create multiple commits (pass --squash to fold into one)." >&2
      fi
      git -C "$wt_dir_real" add -A
      git -C "$wt_dir_real" commit -q -m "$commit_msg"
    elif (( pre_existing_count > 0 )) && [[ -n "$commit_msg" ]]; then
      echo "Warning: worktree already has ${pre_existing_count} commit(s) and a clean working tree; --message is ignored (pass --squash to rewrite into a single commit)." >&2
    fi

    wt_head="$(git -C "$wt_dir_real" rev-parse HEAD)"
    if [[ -n "$expect_head" ]]; then
      expect_full="$(git -C "$wt_dir_real" rev-parse --verify "${expect_head}^{commit}")"
      if [[ "$wt_head" != "$expect_full" ]]; then
        echo "Worktree HEAD ($wt_head) does not match --expect-head ($expect_full)" >&2
        exit 2
      fi
    fi

    # Capture commit list explicitly against target_branch..wt_head so rebased worktrees
    # (after conflict resolution via `git rebase <target_branch>`) never replay already-landed commits.
    if ! rev_list_out="$(git -C "$wt_dir_real" rev-list --reverse "${target_branch}..${wt_head}")"; then
      echo "Failed to list commits in ${target_branch}..${wt_head} for $wt_dir_real" >&2
      exit 4
    fi
    merge_commits="$(git -C "$wt_dir_real" rev-list --merges "${target_branch}..${wt_head}")"
    if [[ -n "$merge_commits" ]]; then
      echo "Refusing to cherry-pick range containing merge commits: $(printf '%s' "$merge_commits" | paste -sd ',' -)" >&2
      exit 2
    fi

    commits=()
    while IFS= read -r sha; do
      [[ -n "$sha" ]] && commits+=("$sha")
    done <<< "$rev_list_out"

    if (( ${#commits[@]} > 1 )); then
      echo "Warning: landing ${#commits[@]} commits onto ${target_branch}:" >&2
      git -C "$wt_dir_real" log --reverse --oneline "${target_branch}..${wt_head}" | sed 's/^/  - /' >&2
    fi

    if (( ${#commits[@]} == 0 )); then
      if [[ "$keep_on_success" != "1" ]]; then
        git -C "$repo_root_real" worktree remove --force "$wt_dir_real"
        git -C "$repo_root_real" branch -d "$wt_branch" >/dev/null 2>&1 || git -C "$repo_root_real" branch -D "$wt_branch" >/dev/null 2>&1 || true
        rm -f "$meta_file"
      fi
      printf 'landed=noop\ntarget_branch=%s\ncleaned=%s\n' "$target_branch" "$((1 - keep_on_success))"
      exit 0
    fi

    orig_head="$(git -C "$repo_root_real" rev-parse HEAD)"
    cp_err=""
    if ! cp_err="$(git -C "$repo_root_real" cherry-pick "${commits[@]}" 2>&1)"; then
      conflicts="$(git -C "$repo_root_real" diff --name-only --diff-filter=U | paste -sd ',' -)"
      if [[ -e "$repo_git_dir/CHERRY_PICK_HEAD" || -d "$repo_git_dir/sequencer" ]]; then
        git -C "$repo_root_real" cherry-pick --abort >/dev/null 2>&1 || true
      fi
      # Guarantee atomic rollback: restore exact orig_head if multi-commit sequence partially advanced.
      if [[ "$(git -C "$repo_root_real" rev-parse HEAD)" != "$orig_head" ]]; then
        git -C "$repo_root_real" reset --hard -q "$orig_head"
      fi
      if [[ -n "$conflicts" ]]; then
        printf 'landed=conflict\ntarget_branch=%s\nworktree_dir=%s\nworktree_branch=%s\nconflict_files=%s\n' \
          "$target_branch" "$wt_dir_real" "$wt_branch" "$conflicts"
        exit 3
      else
        printf 'landed=error\ntarget_branch=%s\nworktree_dir=%s\nworktree_branch=%s\nerror=%s\n' \
          "$target_branch" "$wt_dir_real" "$wt_branch" "$(printf '%s' "$cp_err" | tr '\n' ' ' | cut -c1-240)"
        exit 4
      fi
    fi

    landed_head="$(git -C "$repo_root_real" rev-parse --short HEAD)"
    pushed="0"
    if [[ "$do_push" == "1" ]]; then
      if ! git -C "$repo_root_real" push -q origin "$target_branch"; then
        printf 'landed=ok\ntarget_branch=%s\nlanded_head=%s\ncommits_landed=%s\npushed=failed\ncleaned=0\n' \
          "$target_branch" "$landed_head" "${#commits[@]}"
        exit 4
      fi
      pushed="1"
    fi

    cleaned="0"
    if [[ "$keep_on_success" != "1" ]]; then
      git -C "$repo_root_real" worktree remove --force "$wt_dir_real"
      git -C "$repo_root_real" branch -D "$wt_branch" >/dev/null 2>&1 || true
      rm -f "$meta_file"
      cleaned="1"
    fi

    printf 'landed=ok\ntarget_branch=%s\nlanded_head=%s\ncommits_landed=%s\npushed=%s\ncleaned=%s\n' \
      "$target_branch" "$landed_head" "${#commits[@]}" "$pushed" "$cleaned"
    ;;

  remove)
    repo_dir="$(pwd)"
    wt_dir=""
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --repo) require_arg "$1" "$#"; repo_dir="$2"; shift 2 ;;
        --worktree) require_arg "$1" "$#"; wt_dir="$2"; shift 2 ;;
        *) echo "Unknown option for remove: $1" >&2; exit 2 ;;
      esac
    done
    if [[ -z "$wt_dir" ]]; then
      echo "--worktree is required for remove" >&2
      exit 2
    fi
    repo_root="$(git -C "$repo_dir" rev-parse --show-toplevel)"
    repo_root_real="$(realpath_py "$repo_root")"

    wt_branch=""
    if [[ -d "$wt_dir" ]]; then
      wt_dir_real="$(realpath_py "$wt_dir")"
      if [[ "$wt_dir_real" == "$repo_root_real" ]]; then
        echo "Refusing to remove main repository directory: $wt_dir_real" >&2
        exit 2
      fi
      if ! is_registered_worktree "$repo_root_real" "$wt_dir_real"; then
        echo "Refusing to remove unregistered directory: $wt_dir_real" >&2
        exit 2
      fi
      wt_branch="$(git -C "$wt_dir_real" symbolic-ref --short HEAD 2>/dev/null || true)"
      if [[ -z "$wt_branch" || "$wt_branch" != wt/* ]]; then
        echo "Refusing to force-remove non-orchestrator worktree (branch=${wt_branch:-detached}): $wt_dir_real" >&2
        exit 2
      fi
      git -C "$repo_root_real" worktree remove --force "$wt_dir_real"
      git -C "$repo_root_real" branch -D "$wt_branch" >/dev/null 2>&1 || true
      rm -f "$(branch_meta_file "$wt_branch")"
      printf 'removed=%s\nbranch_deleted=%s\n' "$wt_dir_real" "$wt_branch"
    else
      git -C "$repo_root_real" worktree prune
      printf 'removed=%s\nbranch_deleted=\n' "$wt_dir"
    fi
    ;;

  list)
    repo_dir="$(pwd)"
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --repo) require_arg "$1" "$#"; repo_dir="$2"; shift 2 ;;
        *) echo "Unknown option for list: $1" >&2; exit 2 ;;
      esac
    done
    repo_root="$(git -C "$repo_dir" rev-parse --show-toplevel)"
    # Use python3 -c (NOT heredoc) so piped stdin from `git worktree list` is read cleanly.
    git -C "$repo_root" worktree list --porcelain | python3 -c '
import sys
blocks = sys.stdin.read().strip().split("\n\n")
for b in blocks:
    if not b.strip():
        continue
    lines = dict(line.split(" ", 1) for line in b.splitlines() if " " in line)
    branch = lines.get("branch", "")
    if branch.startswith("refs/heads/wt/"):
        wt = lines.get("worktree", "")
        short_br = branch.replace("refs/heads/", "", 1)
        head = lines.get("HEAD", "")[:10]
        print(f"{wt}  [{short_br}]  {head}")
'
    ;;

  prune)
    repo_dir="$(pwd)"
    force_prune="0"
    while [[ $# -gt 0 ]]; do
      case "$1" in
        --repo) require_arg "$1" "$#"; repo_dir="$2"; shift 2 ;;
        --force) force_prune="1"; shift ;;
        *) echo "Unknown option for prune: $1" >&2; exit 2 ;;
      esac
    done
    repo_root="$(git -C "$repo_dir" rev-parse --show-toplevel)"
    git -C "$repo_root" worktree prune
    active_branches="$(git -C "$repo_root" worktree list --porcelain | awk '/^branch refs\/heads\/wt\//{sub("refs/heads/","",$2); print $2}')"
    while IFS= read -r br; do
      [[ -z "$br" ]] && continue
      if printf '%s\n' "$active_branches" | grep -Fxq "$br"; then
        continue
      fi
      if [[ "$force_prune" == "1" ]] || is_branch_landed "$repo_root" "$br"; then
        git -C "$repo_root" branch -D "$br" >/dev/null 2>&1 || true
        rm -f "$(branch_meta_file "$br")"
        echo "pruned_branch=$br"
      else
        echo "kept_unmerged_branch=$br (use --force to delete)"
      fi
    done < <(git -C "$repo_root" for-each-ref --format='%(refname:short)' refs/heads/wt/)
    ;;

  *)
    echo "Unknown command: $cmd" >&2
    usage >&2
    exit 2
    ;;
esac
