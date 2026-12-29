#!/usr/bin/env python3
"""Minimal deterministic git helper for the main-controller review-loop skill.

Provides three subcommands (all emit compact JSON to stdout):
  - init:     resolve base/merge-base, snapshot worktree without mutating index,
              check dirty overlap under --committed-only, filter noise/tests/
              pure R100 renames, stratify large diffs into tier1 (core) and
              tier2 (boilerplate), and emit diff file(s) + grouped file map.
  - snapshot: capture current working tree (incl. untracked) as a Git tree SHA.
  - delta:    compute exact diff between --pre and --post (or current worktree),
              write delta diff file, and verify all --expected-files were touched.
"""
from __future__ import annotations

import argparse
import datetime as dt
import fnmatch
import json
import os
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

MAX_SINGLE_CHUNK_CHARS = 60_000
LARGE_DIFF_LINES_THRESHOLD = 2500

DEFAULT_NOISE_PATTERNS = (
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "poetry.lock",
    "Cargo.lock",
    "go.sum",
    "composer.lock",
    "Gemfile.lock",
    "*.min.js",
    "*.min.css",
    "*.map",
    "*.svg",
    "*.png",
    "*.jpg",
    "*.jpeg",
    "*.gif",
    "*.webp",
    "*.ico",
    "*.pdf",
    "*.jar",
    "*.class",
    "*.zip",
    "*.gz",
    "*.woff",
    "*.woff2",
    "*.ttf",
)

# Conservative boilerplate suffixes/dirs: only pure data models & mappers go to tier2.
# Core logic, services, controllers, consumers, configs, SQL/XML always stay in tier1.
BOILERPLATE_SUFFIXES = (
    "DTO.java",
    "Dto.java",
    "VO.java",
    "Vo.java",
    "PO.java",
    "DO.java",
    "Entity.java",
    "Req.java",
    "Request.java",
    "Resp.java",
    "Response.java",
    "Param.java",
    "Params.java",
    "Query.java",
    "Cmd.java",
    "Command.java",
    "Enum.java",
    "Enums.java",
    "Constant.java",
    "Constants.java",
    "Converter.java",
    "Assembler.java",
    "Event.java",
    "Msg.java",
    "Message.java",
)

BOILERPLATE_DIR_SEGMENTS = (
    "/dto/",
    "/vo/",
    "/model/",
    "/entity/",
    "/enums/",
    "/constant/",
    "/constants/",
    "/converter/",
    "/assembler/",
    "/req/",
    "/resp/",
    "/request/",
    "/response/",
    "/types/",
)

CORE_FORCE_KEYWORDS = (
    "Service",
    "Controller",
    "Consumer",
    "Producer",
    "Listener",
    "Handler",
    "Manager",
    "Facade",
    "Client",
    "Feign",
    "Dubbo",
    "Rpc",
    "Repository",
    "Dao",
    "DAO",
    "Mapper",
    "Config",
    "Configuration",
    "Aspect",
    "Interceptor",
    "Filter",
    "Guard",
    "Lock",
    "Job",
    "Task",
    "Scheduler",
    "StateMachine",
)


@dataclass(frozen=True)
class FileChange:
    path: str
    git_paths: tuple[str, ...]
    added: int
    deleted: int
    is_binary: bool
    is_test: bool
    is_pure_rename: bool
    tier: str  # "core" | "boilerplate"

    @property
    def total_lines(self) -> int:
        return self.added + self.deleted


def run_git(
    repo_dir: Path,
    args: list[str],
    env: dict[str, str] | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    merged = os.environ.copy()
    if env:
        merged.update(env)
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        env=merged,
        text=True,
        capture_output=True,
        check=check,
    )


def get_repo_paths(cwd: Path) -> tuple[Path, Path]:
    top = run_git(cwd, ["rev-parse", "--show-toplevel"]).stdout.strip()
    git_dir = run_git(cwd, ["rev-parse", "--git-dir"]).stdout.strip()
    repo_dir = Path(top).resolve()
    git_dir_path = Path(git_dir)
    if not git_dir_path.is_absolute():
        git_dir_path = (cwd / git_dir_path).resolve()
    return repo_dir, git_dir_path


def snapshot_worktree_tree(repo_dir: Path, git_dir: Path) -> str:
    """Create a Git tree SHA for current worktree (incl. untracked) without touching index."""
    fd, tmp_idx = tempfile.mkstemp(prefix="review-loop-idx-")
    os.close(fd)
    try:
        real_index = git_dir / "index"
        if real_index.exists():
            shutil.copy2(real_index, tmp_idx)
        else:
            os.unlink(tmp_idx)
        env = {"GIT_INDEX_FILE": tmp_idx}
        run_git(repo_dir, ["add", "-A"], env=env)
        return run_git(repo_dir, ["write-tree"], env=env).stdout.strip()
    finally:
        if os.path.exists(tmp_idx):
            os.unlink(tmp_idx)


def is_test_file(path: str) -> bool:
    norm = f"/{path.lstrip('/')}"
    name = Path(path).name
    if any(seg in norm for seg in ("/src/test/", "/tests/", "/__tests__/")):
        return True
    if name.endswith(("Test.java", "Tests.java", "IT.java", "Test.kt", "_test.py", "_test.go")):
        return True
    if name.startswith("test_") and name.endswith(".py"):
        return True
    return ".test." in name or ".spec." in name


def classify_tier(path: str) -> str:
    """Return 'boilerplate' only for conservative pure data/mapper files; else 'core'."""
    name = Path(path).name
    stem = Path(path).stem
    norm = f"/{path.lstrip('/').lower()}"
    ext = Path(path).suffix.lower()

    if ext in (".sql", ".lua", ".xml", ".yml", ".yaml", ".properties", ".toml", ".sh"):
        return "core"
    if any(kw in stem for kw in CORE_FORCE_KEYWORDS):
        return "core"
    if name.endswith(BOILERPLATE_SUFFIXES):
        return "boilerplate"
    if ext in (".java", ".kt", ".ts", ".d.ts", ".go", ".py") and any(
        seg in norm for seg in BOILERPLATE_DIR_SEGMENTS
    ):
        return "boilerplate"
    return "core"


def should_exclude(path: str, is_binary: bool, extra_excludes: tuple[str, ...]) -> bool:
    if is_binary:
        return True
    name = Path(path).name
    for pat in DEFAULT_NOISE_PATTERNS + extra_excludes:
        if fnmatch.fnmatch(name, pat) or fnmatch.fnmatch(path, pat):
            return True
    return False


def parse_numstat_z(raw: str) -> list[FileChange]:
    tokens = raw.split("\0")
    changes: list[FileChange] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if not tok:
            i += 1
            continue
        parts = tok.split("\t", 2)
        if len(parts) < 3:
            i += 1
            continue
        add_s, del_s, path_s = parts
        is_rename = False
        if path_s == "":
            if i + 2 >= n:
                break
            old_path, new_path = tokens[i + 1], tokens[i + 2]
            i += 3
            path = new_path
            is_rename = old_path != new_path
            git_paths = (old_path, new_path) if is_rename else (new_path,)
        else:
            path = path_s
            git_paths = (path_s,)
            i += 1
        is_binary = add_s == "-" or del_s == "-"
        added = int(add_s) if add_s.isdigit() else 0
        deleted = int(del_s) if del_s.isdigit() else 0
        is_pure_rename = is_rename and not is_binary and added == 0 and deleted == 0
        changes.append(
            FileChange(
                path=path,
                git_paths=git_paths,
                added=added,
                deleted=deleted,
                is_binary=is_binary,
                is_test=is_test_file(path),
                is_pure_rename=is_pure_rename,
                tier=classify_tier(path),
            )
        )
    return changes


def git_diff_for_paths(repo_dir: Path, from_ref: str, to_ref: str, git_paths: list[str]) -> str:
    dedup = list(dict.fromkeys(git_paths))
    return run_git(repo_dir, ["diff", "-M", from_ref, to_ref, "--", *dedup]).stdout


def chunk_label(files: list[FileChange], tier: str) -> str:
    if not files:
        return "empty"
    if len(files) == 1:
        label = files[0].path
    else:
        parents = [str(Path(f.path).parent) for f in files]
        try:
            common = os.path.commonpath(parents)
        except ValueError:
            common = ""
        label = common if (common and common != ".") else f"{Path(files[0].path).parent} 等"
    if len(label) > 60:
        label = "..." + label[-57:]
    if all(f.is_test for f in files):
        return f"[test] {label}"
    if tier == "boilerplate":
        return f"[tier2-boilerplate] {label}"
    return label


def build_chunks(
    repo_dir: Path,
    from_ref: str,
    to_ref: str,
    kept: list[FileChange],
    max_lines: int,
    max_chars: int,
    max_files: int,
) -> list[tuple[list[FileChange], str, bool]]:
    if not kept:
        return []
    total_lines = sum(f.total_lines for f in kept)
    if total_lines <= max_lines and len(kept) <= max_files:
        full_diff = git_diff_for_paths(repo_dir, from_ref, to_ref, [p for f in kept for p in f.git_paths])
        if len(full_diff) <= max_chars:
            return [(kept, full_diff, False)]

    ordered = sorted(kept, key=lambda f: (f.is_test, str(Path(f.path).parent), f.path))
    dir_groups: list[list[FileChange]] = []
    for fc in ordered:
        key = (fc.is_test, str(Path(fc.path).parent))
        if dir_groups and (dir_groups[-1][0].is_test, str(Path(dir_groups[-1][0].path).parent)) == key:
            dir_groups[-1].append(fc)
        else:
            dir_groups.append([fc])

    units: list[tuple[list[FileChange], int, str]] = []
    for grp in dir_groups:
        grp_lines = sum(f.total_lines for f in grp)
        if len(grp) <= max_files and grp_lines <= max_lines:
            grp_diff = git_diff_for_paths(repo_dir, from_ref, to_ref, [p for f in grp for p in f.git_paths])
            if len(grp_diff) <= max_chars or len(grp) == 1:
                units.append((grp, grp_lines, grp_diff))
                continue
        for fc in grp:
            f_diff = git_diff_for_paths(repo_dir, from_ref, to_ref, list(fc.git_paths))
            units.append(([fc], fc.total_lines, f_diff))

    packed: list[tuple[list[FileChange], list[str]]] = []
    cur_files: list[FileChange] = []
    cur_diffs: list[str] = []
    cur_lines = 0
    cur_chars = 0
    cur_is_test: bool | None = None

    for u_files, u_lines, u_diff in units:
        u_is_test = u_files[0].is_test
        u_chars = len(u_diff)
        exceed = cur_files and (
            cur_is_test != u_is_test
            or len(cur_files) + len(u_files) > max_files
            or cur_lines + u_lines > max_lines
            or cur_chars + u_chars > max_chars
        )
        if exceed:
            packed.append((cur_files, cur_diffs))
            cur_files, cur_diffs, cur_lines, cur_chars, cur_is_test = [], [], 0, 0, None
        cur_files.extend(u_files)
        cur_diffs.append(u_diff)
        cur_lines += u_lines
        cur_chars += u_chars
        cur_is_test = u_is_test
    if cur_files:
        packed.append((cur_files, cur_diffs))

    result: list[tuple[list[FileChange], str, bool]] = []
    for files, diffs in packed:
        diff_text = "".join(diffs)
        truncated = False
        if len(diff_text) > MAX_SINGLE_CHUNK_CHARS:
            diff_text = diff_text[:MAX_SINGLE_CHUNK_CHARS] + "\n... [DIFF TRUNCATED — READ FILE DIRECTLY] ...\n"
            truncated = True
        result.append((files, diff_text, truncated))
    return result


def normalize_path(raw: str) -> str:
    p = raw.strip().split("#", 1)[0]
    if ":" in p and not p.startswith("/"):
        p = p.split(":", 1)[0]
    if p.startswith(("a/", "b/")):
        p = p[2:]
    return p.lstrip("./")


def get_dirty_files(repo_dir: Path) -> tuple[list[str], list[str]]:
    """Return (tracked_dirty_files, untracked_files)."""
    out = run_git(repo_dir, ["status", "--porcelain", "-z"]).stdout
    tracked: list[str] = []
    untracked: list[str] = []
    tokens = out.split("\0")
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        if not entry:
            i += 1
            continue
        code = entry[:2]
        path = entry[3:]
        if code == "??":
            untracked.append(path)
            i += 1
        elif code[0] in ("R", "C") or code[1] in ("R", "C"):
            tracked.append(path)
            i += 2
        else:
            tracked.append(path)
            i += 1
    return sorted(set(tracked)), sorted(set(untracked))


def cmd_init(args: argparse.Namespace) -> int:
    repo_dir, git_dir = get_repo_paths(Path(args.repo).resolve())
    if args.base:
        base_ref = args.base
        if run_git(repo_dir, ["rev-parse", "--verify", base_ref], check=False).returncode != 0:
            print(json.dumps({"error": f"无效的 --base 引用: {base_ref}"}, ensure_ascii=False))
            return 2
    else:
        base_ref = "HEAD"
        for candidate in ("origin/master", "origin/main", "HEAD"):
            if run_git(repo_dir, ["rev-parse", "--verify", candidate], check=False).returncode == 0:
                base_ref = candidate
                break

    mb = run_git(repo_dir, ["merge-base", base_ref, "HEAD"], check=False)
    diff_base = mb.stdout.strip() if mb.returncode == 0 and mb.stdout.strip() else base_ref
    base_label = f"{base_ref} (merge-base {diff_base[:8]})" if diff_base != base_ref else base_ref

    initial_tree = snapshot_worktree_tree(repo_dir, git_dir)
    if args.committed_only:
        target_tree = run_git(repo_dir, ["rev-parse", "HEAD^{tree}"]).stdout.strip()
        base_label = f"{base_label} [committed-only]"
    else:
        target_tree = initial_tree

    tracked_dirty, untracked_dirty = get_dirty_files(repo_dir)
    raw = run_git(repo_dir, ["diff", "-M", "--numstat", "-z", diff_base, target_tree]).stdout
    all_changes = parse_numstat_z(raw)

    extra_excludes = tuple(args.exclude or ())
    kept: list[FileChange] = []
    skipped_noise: list[str] = []
    skipped_tests: list[str] = []
    skipped_renames: list[str] = []
    for fc in all_changes:
        if fc.is_pure_rename:
            skipped_renames.append(fc.path)
        elif should_exclude(fc.path, fc.is_binary, extra_excludes):
            skipped_noise.append(fc.path)
        elif fc.is_test and not args.include_tests:
            skipped_tests.append(fc.path)
        else:
            kept.append(fc)

    reviewed_set = {fc.path for fc in kept}
    dirty_overlap = sorted(reviewed_set.intersection(tracked_dirty)) if args.committed_only else []

    out_dir = (
        Path(args.out_dir).expanduser().resolve()
        if args.out_dir
        else Path(tempfile.mkdtemp(prefix=f"review-loop-{dt.datetime.now().strftime('%Y%m%d-%H%M%S')}-"))
    )
    out_dir.mkdir(parents=True, exist_ok=True)

    total_lines = sum(f.total_lines for f in kept)
    tiered_mode = args.tiered or total_lines > args.max_lines or len(kept) > args.max_files

    tier1_chunks_data: list[dict[str, object]] = []
    tier2_chunks_data: list[dict[str, object]] = []
    all_chunks_data: list[dict[str, object]] = []

    if tiered_mode and kept:
        core_files = [f for f in kept if f.tier == "core"]
        boiler_files = [f for f in kept if f.tier == "boilerplate"]

        # Tighten core chunk budgets on large diffs to keep reviewer context clean
        core_max_lines = min(args.max_lines, 900) if total_lines > LARGE_DIFF_LINES_THRESHOLD else args.max_lines
        core_max_chars = min(args.max_chars, 32_000) if total_lines > LARGE_DIFF_LINES_THRESHOLD else args.max_chars
        core_max_files = min(args.max_files, 10) if total_lines > LARGE_DIFF_LINES_THRESHOLD else args.max_files

        core_raw = build_chunks(
            repo_dir, diff_base, target_tree, core_files, core_max_lines, core_max_chars, core_max_files
        )
        boiler_raw = build_chunks(
            repo_dir, diff_base, target_tree, boiler_files, args.max_lines, args.max_chars, args.max_files
        )

        seq = 0
        for idx, (files, diff_text, truncated) in enumerate(core_raw, 1):
            seq += 1
            diff_file = out_dir / (f"r1-tier1-chunk-{idx}.diff" if len(core_raw) > 1 or boiler_raw else "r1-scope.diff")
            diff_file.write_text(diff_text, encoding="utf-8")
            entry: dict[str, object] = {
                "index": seq,
                "tier": "core",
                "label": chunk_label(files, "core"),
                "files": [f.path for f in files],
                "added": sum(f.added for f in files),
                "deleted": sum(f.deleted for f in files),
                "diff_file": str(diff_file),
                "truncated": truncated,
            }
            tier1_chunks_data.append(entry)
            all_chunks_data.append(entry)

        for idx, (files, diff_text, truncated) in enumerate(boiler_raw, 1):
            seq += 1
            diff_file = out_dir / f"r1-tier2-chunk-{idx}.diff"
            diff_file.write_text(diff_text, encoding="utf-8")
            entry = {
                "index": seq,
                "tier": "boilerplate",
                "label": chunk_label(files, "boilerplate"),
                "files": [f.path for f in files],
                "added": sum(f.added for f in files),
                "deleted": sum(f.deleted for f in files),
                "diff_file": str(diff_file),
                "truncated": truncated,
            }
            tier2_chunks_data.append(entry)
            all_chunks_data.append(entry)
    else:
        raw_chunks = build_chunks(
            repo_dir, diff_base, target_tree, kept, args.max_lines, args.max_chars, args.max_files
        )
        for idx, (files, diff_text, truncated) in enumerate(raw_chunks, 1):
            diff_file = out_dir / (f"r1-chunk-{idx}.diff" if len(raw_chunks) > 1 else "r1-scope.diff")
            diff_file.write_text(diff_text, encoding="utf-8")
            entry = {
                "index": idx,
                "tier": "core",
                "label": chunk_label(files, "core"),
                "files": [f.path for f in files],
                "added": sum(f.added for f in files),
                "deleted": sum(f.deleted for f in files),
                "diff_file": str(diff_file),
                "truncated": truncated,
            }
            tier1_chunks_data.append(entry)
            all_chunks_data.append(entry)

    file_map_file: str | None = None
    if len(all_chunks_data) > 1 or skipped_renames or skipped_tests:
        map_lines: list[str] = [f"# 全分支变更文件地图（相对 {base_label}）", ""]
        if tier1_chunks_data:
            map_lines.append("## Tier 1 核心逻辑分片（双审精审）")
            for c in tier1_chunks_data:
                map_lines.append(
                    f"- [分片 {c['index']}] {c['label']} (+{c['added']}/-{c['deleted']}): "
                    + ", ".join(c["files"])  # type: ignore[arg-type]
                )
            map_lines.append("")
        if tier2_chunks_data:
            map_lines.append("## Tier 2 低风险样板分片（单审快扫或按需点查）")
            for c in tier2_chunks_data:
                map_lines.append(
                    f"- [分片 {c['index']}] {c['label']} (+{c['added']}/-{c['deleted']}): "
                    + ", ".join(c["files"])  # type: ignore[arg-type]
                )
            map_lines.append("")
        if skipped_renames or skipped_tests or skipped_noise:
            map_lines.append("## 已自动过滤（0 Token 跳过）")
            if skipped_renames:
                map_lines.append(f"- 纯重命名 R100（{len(skipped_renames)}）: " + ", ".join(skipped_renames[:20]))
            if skipped_tests:
                map_lines.append(f"- 测试文件（{len(skipped_tests)}，默认跳过；核查保真度可按需点查）: " + ", ".join(skipped_tests[:20]))
            if skipped_noise:
                map_lines.append(f"- 二进制/锁/排除文件（{len(skipped_noise)}）")
            map_lines.append("")
        fmap = out_dir / "file-map.md"
        fmap.write_text("\n".join(map_lines), encoding="utf-8")
        file_map_file = str(fmap)

    is_large_diff = total_lines > LARGE_DIFF_LINES_THRESHOLD or len(tier1_chunks_data) > 3

    payload = {
        "repo_dir": str(repo_dir),
        "out_dir": str(out_dir),
        "base_label": base_label,
        "diff_base": diff_base,
        "initial_tree": initial_tree,
        "target_tree": target_tree,
        "tracked_dirty_files": tracked_dirty,
        "untracked_files": untracked_dirty,
        "dirty_overlap_files": dirty_overlap,
        "total_files": len(kept),
        "added": sum(f.added for f in kept),
        "deleted": sum(f.deleted for f in kept),
        "tiered_mode": tiered_mode,
        "is_large_diff": is_large_diff,
        "skipped_renames": skipped_renames,
        "skipped_tests": skipped_tests,
        "skipped_noise": skipped_noise,
        "tier1_chunks": tier1_chunks_data,
        "tier2_chunks": tier2_chunks_data,
        "chunks": all_chunks_data,
        "file_map_file": file_map_file,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def cmd_snapshot(args: argparse.Namespace) -> int:
    repo_dir, git_dir = get_repo_paths(Path(args.repo).resolve())
    print(json.dumps({"tree": snapshot_worktree_tree(repo_dir, git_dir)}, ensure_ascii=False))
    return 0


def cmd_delta(args: argparse.Namespace) -> int:
    repo_dir, git_dir = get_repo_paths(Path(args.repo).resolve())
    post_tree = args.post or snapshot_worktree_tree(repo_dir, git_dir)

    raw = run_git(repo_dir, ["diff", "-M", "--numstat", "-z", args.pre, post_tree]).stdout
    all_changes = parse_numstat_z(raw)
    extra_excludes = tuple(args.exclude or ())

    kept: list[FileChange] = []
    skipped_tests: list[str] = []
    skipped_noise: list[str] = []
    skipped_renames: list[str] = []
    for fc in all_changes:
        if fc.is_pure_rename:
            skipped_renames.append(fc.path)
        elif should_exclude(fc.path, fc.is_binary, extra_excludes):
            skipped_noise.append(fc.path)
        elif fc.is_test and not args.include_tests:
            skipped_tests.append(fc.path)
        else:
            kept.append(fc)

    all_changed_paths = sorted({fc.path for fc in all_changes})
    diff_text = (
        git_diff_for_paths(repo_dir, args.pre, post_tree, [p for f in kept for p in f.git_paths])
        if kept
        else ""
    )
    out_file: str | None = None
    if args.out:
        out_path = Path(args.out).expanduser().resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(diff_text, encoding="utf-8")
        out_file = str(out_path)

    expected: list[str] = []
    if args.expected_files:
        for item in args.expected_files.split(","):
            norm = normalize_path(item)
            if norm:
                expected.append(norm)
    changed_set = set(all_changed_paths)
    untouched = [f for f in dict.fromkeys(expected) if f not in changed_set]

    payload = {
        "pre_tree": args.pre,
        "post_tree": post_tree,
        "has_delta": bool(diff_text.strip()),
        "has_any_change": bool(changed_set),
        "changed_files": [f.path for f in kept],
        "all_changed_files": all_changed_paths,
        "added": sum(f.added for f in kept),
        "deleted": sum(f.deleted for f in kept),
        "skipped_renames": skipped_renames,
        "skipped_tests": skipped_tests,
        "skipped_noise": skipped_noise,
        "untouched_expected_files": untouched,
        "diff_file": out_file,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Deterministic Git helper for review-loop")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", help="Initialize review scope, snapshot, and tiered diff file(s)")
    p_init.add_argument("--repo", default=".")
    p_init.add_argument("--base", default=None)
    p_init.add_argument("--committed-only", action="store_true")
    p_init.add_argument("--include-tests", action="store_true")
    p_init.add_argument("--tiered", action="store_true", help="Force tier1/tier2 risk stratification")
    p_init.add_argument("--exclude", action="append", default=[])
    p_init.add_argument("--max-lines", type=int, default=1200)
    p_init.add_argument("--max-chars", type=int, default=40_000)
    p_init.add_argument("--max-files", type=int, default=15)
    p_init.add_argument("--out-dir", default=None)
    p_init.set_defaults(func=cmd_init)

    p_snap = sub.add_parser("snapshot", help="Capture non-mutating worktree tree SHA")
    p_snap.add_argument("--repo", default=".")
    p_snap.set_defaults(func=cmd_snapshot)

    p_delta = sub.add_parser("delta", help="Compute round delta diff and verify expected files")
    p_delta.add_argument("--repo", default=".")
    p_delta.add_argument("--pre", required=True)
    p_delta.add_argument("--post", default=None)
    p_delta.add_argument("--expected-files", default="")
    p_delta.add_argument("--out", default=None)
    p_delta.add_argument("--include-tests", action="store_true")
    p_delta.add_argument("--exclude", action="append", default=[])
    p_delta.set_defaults(func=cmd_delta)

    args = parser.parse_args()
    try:
        return args.func(args)
    except subprocess.CalledProcessError as exc:
        print(json.dumps({"error": exc.stderr.strip() or str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
