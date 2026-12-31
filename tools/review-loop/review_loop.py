#!/usr/bin/env python3
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

TOOL_DIR = Path(__file__).resolve().parent
SCHEMAS_DIR = TOOL_DIR / "schemas"
PROMPTS_DIR = TOOL_DIR / "prompts"


def log(msg: str) -> None:
    ts = dt.datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


def run_git(
    repo_dir: Path, args: list[str], env: dict[str, str] | None = None, check: bool = True
) -> subprocess.CompletedProcess[str]:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)
    return subprocess.run(
        ["git", *args],
        cwd=str(repo_dir),
        env=merged_env,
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
    """Create a Git tree SHA representing current working tree (incl. untracked)
    without mutating the real Git index or working tree."""
    tmp_fd, tmp_idx = tempfile.mkstemp(prefix="review-loop-idx-")
    os.close(tmp_fd)
    try:
        real_index = git_dir / "index"
        if real_index.exists():
            shutil.copy2(real_index, tmp_idx)
        else:
            os.unlink(tmp_idx)
        env = {"GIT_INDEX_FILE": tmp_idx}
        run_git(repo_dir, ["add", "-A"], env=env)
        tree_sha = run_git(repo_dir, ["write-tree"], env=env).stdout.strip()
        return tree_sha
    finally:
        if os.path.exists(tmp_idx):
            os.unlink(tmp_idx)


def compute_diff(repo_dir: Path, from_ref: str, to_ref: str) -> tuple[str, str, int, int]:
    """Return (diff_stat, diff_text, added_lines, deleted_lines)."""
    stat = run_git(repo_dir, ["diff", "--stat", from_ref, to_ref]).stdout.strip()
    diff_text = run_git(repo_dir, ["diff", from_ref, to_ref]).stdout
    numstat = run_git(repo_dir, ["diff", "--numstat", from_ref, to_ref]).stdout.strip()

    added = 0
    deleted = 0
    for line in numstat.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
            added += int(parts[0])
            deleted += int(parts[1])
    return stat, diff_text, added, deleted


def render_template(template_path: Path, replacements: dict[str, str]) -> str:
    content = template_path.read_text(encoding="utf-8")
    for key, value in replacements.items():
        content = content.replace(f"{{{{{key}}}}}", value)
    return content


def _trim_check_output(output: str, max_chars: int = 12_000) -> str:
    """Keep full output when short; otherwise prioritize actual error/failure blocks plus tail."""
    if len(output) <= max_chars:
        return output
    lines = output.splitlines()
    error_markers = (
        "[ERROR]",
        "FAILURE",
        "COMPILATION ERROR",
        "Compilation failure",
        "error:",
        "Exception",
        "AssertionError",
    )

    def _is_error_line(line: str) -> bool:
        if any(m in line for m in error_markers):
            return True
        if "Tests run:" in line and ("Failures: 0, Errors: 0" not in line):
            return True
        return False

    hit_indices: set[int] = set()
    for idx, line in enumerate(lines):
        if _is_error_line(line):
            for near in range(max(0, idx - 1), min(len(lines), idx + 3)):
                hit_indices.add(near)
    if not hit_indices:
        return output[-max_chars:]
    extracted = "\n".join(lines[i] for i in sorted(hit_indices))
    if len(extracted) > 8_000:
        extracted = extracted[:8_000] + "\n... [ERROR LINES TRUNCATED] ..."
    tail = output[-3_000:]
    return f"=== 关键报错摘要 ===\n{extracted}\n\n=== 命令末尾输出 ===\n{tail}"


def run_check_command(repo_dir: Path, check_cmd: str, timeout_sec: int = 300) -> tuple[bool, str]:
    log(f"执行校验命令: {check_cmd}")
    try:
        proc = subprocess.run(
            check_cmd,
            shell=True,
            cwd=str(repo_dir),
            text=True,
            capture_output=True,
            timeout=timeout_sec,
        )
        output = (proc.stdout + "\n" + proc.stderr).strip()
        return proc.returncode == 0, _trim_check_output(output)
    except subprocess.TimeoutExpired:
        return False, f"校验命令超时（>{timeout_sec}s）"


def build_report(
    run_dir: Path | None,
    base_ref: str,
    rounds_run: int,
    stop_reason: str,
    ledger: dict[str, Any],
    warnings: list[str],
    initial_tree: str,
) -> str:
    log_line = (
        f"- **保留的日志目录**: `{run_dir}`"
        if run_dir is not None
        else "- **临时文件**: 已自动清理（如需保留过程日志可加 `--keep-logs`）"
    )
    lines: list[str] = [
        "# Review-Fix Loop 交付报告",
        "",
        f"- **基准 Ref**: `{base_ref}`",
        f"- **执行轮次**: {rounds_run}",
        f"- **结束原因**: {stop_reason}",
        f"- **初始快照 Tree SHA**: `{initial_tree}`（如需对比整体修复差异：`git diff {initial_tree}`）",
        log_line,
        "",
    ]

    if warnings:
        lines.append("## ⚠️ 告警")
        for w in warnings:
            lines.append(f"- {w}")
        lines.append("")

    fixed = ledger.get("fixed", [])
    lines.append(f"## ✅ 已自动修复 / 轻量兜底（{len(fixed)} 项）")
    if not fixed:
        lines.append("- 无")
    else:
        for item in fixed:
            src = "+".join(item.get("sources", []))
            lines.append(
                f"- **[Round {item['round']}][{item['verdict']}][{item['severity']}]** "
                f"`{item['file']}:{item['line']}` ({src}) — {item['title']}"
            )
            lines.append(f"  - 处理方式：{item['fix_instruction']}")
    lines.append("")

    wont_fix = ledger.get("wont_fix", [])
    lines.append(f"## ⏭️ 已自动拦截 / 忽略（{len(wont_fix)} 项，避免过度防御）")
    if not wont_fix:
        lines.append("- 无")
    else:
        for item in wont_fix:
            src = "+".join(item.get("sources", []))
            lines.append(
                f"- **[Round {item['round']}][{item['severity']}]** "
                f"`{item['file']}:{item['line']}` ({src}) — {item['title']}"
            )
            lines.append(f"  - 拒绝理由：{item['reason']}")
    lines.append("")

    ask_human = ledger.get("ask_human", [])
    lines.append(f"## ❓ 待你拍板的高争议 / 高成本项（{len(ask_human)} 项）")
    if not ask_human:
        lines.append("- 无")
    else:
        for idx, item in enumerate(ask_human, 1):
            src = "+".join(item.get("sources", []))
            lines.append(
                f"{idx}. **[Round {item['round']}][{item['severity']}]** "
                f"`{item['file']}:{item['line']}` ({src}) — {item['title']}"
            )
            lines.append(f"   - 评估说明：{item['reason']}")
    lines.append("")

    return "\n".join(lines)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="review-loop",
        description="Codex + Gemini 4 双审 -> ROI 裁决 -> Gemini 4 修复 自动闭环工具",
    )
    parser.add_argument(
        "--base",
        default=None,
        help="Git 基准 ref（默认 origin/master，自动取与 HEAD 的 merge-base 评审当前分支全部提交及未提交改动；传 HEAD 则只审未提交改动）",
    )
    parser.add_argument(
        "-n",
        "--rounds",
        "--max-rounds",
        dest="max_rounds",
        type=int,
        default=3,
        help="最大 review->fix 循环轮次（默认 3）",
    )
    parser.add_argument(
        "--reviewers",
        default="codex,gemini",
        help="启用的 Reviewer，逗号分隔，可选 codex,gemini（默认 codex,gemini）",
    )
    parser.add_argument(
        "--agy-review-model",
        default="gemini-4-carbon-high",
        help="agy 只读 Reviewer 使用的 Gemini 模型 ID（默认 gemini-4-carbon-high，写审异构）",
    )
    parser.add_argument(
        "--agy-model",
        default="gemini-4-neon-high",
        help="agy Triage / Fixer 使用的 Gemini 模型 ID（默认 gemini-4-neon-high）",
    )
    parser.add_argument(
        "--codex-model",
        default="gpt-6.3-astra",
        help="Codex 使用的模型 ID（默认 gpt-6.3-astra）",
    )
    parser.add_argument(
        "--codex-effort",
        default="medium",
        choices=["low", "medium", "high", "xhigh"],
        help="Codex 推理强度（默认 medium）",
    )
    parser.add_argument(
        "--fixer-mode",
        default="accept-edits",
        choices=["accept-edits", "auto"],
        help="agy 修复阶段权限模式（默认 accept-edits）",
    )
    parser.add_argument(
        "--check-cmd",
        default=None,
        help="可选：每轮修复后执行的编译/单测命令，如 'mvn test-compile'",
    )
    parser.add_argument(
        "--check-timeout",
        type=int,
        default=None,
        help="可选：--check-cmd 超时秒数（默认取 max(300, --timeout)）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅执行第 1 轮双审与 ROI 裁决，不修改任何代码",
    )
    parser.add_argument(
        "--keep-logs",
        action="store_true",
        help="保留每轮原始 JSON/Prompt 日志到 .git/review-loop/<timestamp>/（默认跑完自动删除，不占磁盘）",
    )
    parser.add_argument(
        "--timeout",
        type=int,
        default=600,
        help="单次 Agent 调用超时秒数（默认 600）",
    )
    parser.add_argument(
        "--chunk-max-lines",
        type=int,
        default=1200,
        help="大 Diff 自动分片阈值：单片目标最大改动行数（默认 1200）",
    )
    parser.add_argument(
        "--chunk-max-chars",
        type=int,
        default=40_000,
        help="大 Diff 自动分片阈值：单片目标最大字符数（默认 40000）",
    )
    parser.add_argument(
        "--chunk-workers",
        type=int,
        default=3,
        help="大 Diff 分片时每个 Reviewer 的最大并发分片数（默认 3）",
    )
    parser.add_argument(
        "--include-tests",
        action="store_true",
        help="默认跳过测试文件（如 src/test/*、*Test.java、*.spec.*）；传入此参数则同时评审测试文件",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="额外排除不评审的文件通配符（可重复传入，如 --exclude '*.md'）",
    )
    parser.add_argument(
        "--bloat-multiplier",
        type=float,
        default=1.8,
        help="单轮修复净增行数超过预算倍数时触发膨胀告警（默认 1.8）",
    )
    parser.add_argument(
        "--rules",
        default=None,
        help="可选：额外指定的规范文件路径（会内联进 Prompt；大文档请用 --spec）",
    )
    parser.add_argument(
        "--spec",
        action="append",
        default=[],
        help="可选：实施方案/PRD 文件路径（可重复传入；仅传递路径供按需查阅，不全文内联）",
    )
    parser.add_argument(
        "--committed-only",
        action="store_true",
        help="首轮仅评审已提交的分支改动（merge-base..HEAD），忽略工作区未提交/未跟踪的外部噪音文件",
    )
    return parser.parse_args()


def main() -> int:
    # Lazy local import so tool works via symlink from anywhere
    sys.path.insert(0, str(TOOL_DIR))
    import adapters  # noqa: E402
    import chunking  # noqa: E402

    args = parse_args()
    if args.max_rounds < 1:
        print("错误: --rounds / --max-rounds 必须 >= 1", file=sys.stderr)
        return 2
    if args.chunk_workers < 1:
        print("错误: --chunk-workers 必须 >= 1", file=sys.stderr)
        return 2

    reviewers = [r.strip().lower() for r in args.reviewers.split(",") if r.strip()]
    invalid = [r for r in reviewers if r not in ("codex", "gemini")]
    if invalid or not reviewers:
        print(f"错误: 不支持的 reviewers={args.reviewers}，仅支持 codex,gemini", file=sys.stderr)
        return 2

    try:
        repo_dir, git_dir = get_repo_paths(Path.cwd())
    except subprocess.CalledProcessError:
        print("错误: 当前目录不是 Git 仓库。", file=sys.stderr)
        return 2

    # Resolve base ref (default: origin/master -> fallback origin/main -> HEAD)
    if args.base is not None:
        base_ref = args.base
        if run_git(repo_dir, ["rev-parse", "--verify", base_ref], check=False).returncode != 0:
            print(f"错误: 无效的 Git --base 引用: {base_ref}", file=sys.stderr)
            return 2
    else:
        base_ref = "HEAD"
        for candidate in ("origin/master", "origin/main", "HEAD"):
            if run_git(repo_dir, ["rev-parse", "--verify", candidate], check=False).returncode == 0:
                base_ref = candidate
                break
        if base_ref != "origin/master":
            log(f"未找到默认基准 origin/master，自动回退到 {base_ref}")

    # Use merge-base with HEAD so unrelated commits pushed to origin/master aren't mixed into the diff
    mb_proc = run_git(repo_dir, ["merge-base", base_ref, "HEAD"], check=False)
    diff_base = mb_proc.stdout.strip() if mb_proc.returncode == 0 and mb_proc.stdout.strip() else base_ref
    base_label = f"{base_ref} (merge-base {diff_base[:8]})" if diff_base != base_ref else base_ref

    initial_worktree = snapshot_worktree_tree(repo_dir, git_dir)
    if args.committed_only:
        round1_target_tree = run_git(repo_dir, ["rev-parse", "HEAD^{tree}"]).stdout.strip()
        base_label = f"{base_label} [committed-only]"
    else:
        round1_target_tree = initial_worktree

    stat, diff_text, added, deleted = compute_diff(repo_dir, diff_base, round1_target_tree)
    if not diff_text.strip():
        log(f"相对 {base_label} 没有任何代码变更，无需评审。")
        return 0

    run_id = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    if args.keep_logs:
        run_dir = git_dir / "review-loop" / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
    else:
        run_dir = Path(tempfile.mkdtemp(prefix=f"review-loop-{run_id}-"))

    log(f"仓库: {repo_dir}")
    log(f"初始变更统计（相对 {base_label}）: +{added} / -{deleted} 行")
    log(
        f"本次配置: reviewers={reviewers}, codex={args.codex_model}({args.codex_effort}), "
        f"gemini_review={args.agy_review_model}, gemini_fix={args.agy_model}, "
        f"max_rounds={args.max_rounds}, dry_run={args.dry_run}, "
        f"committed_only={args.committed_only}"
    )
    if args.keep_logs:
        log(f"日志目录: {run_dir}")

    exit_code = 0
    try:
        exit_code = _execute_loop(
            args=args,
            adapters=adapters,
            chunking=chunking,
            repo_dir=repo_dir,
            git_dir=git_dir,
            run_dir=run_dir,
            reviewers=reviewers,
            initial_tree=initial_worktree,
            round1_target_tree=round1_target_tree,
            diff_base=diff_base,
            base_label=base_label,
        )
        return exit_code
    finally:
        if not args.keep_logs and exit_code == 0:
            shutil.rmtree(run_dir, ignore_errors=True)


def _execute_loop(
    *,
    args: argparse.Namespace,
    adapters: Any,
    chunking: Any,
    repo_dir: Path,
    git_dir: Path,
    run_dir: Path,
    reviewers: list[str],
    initial_tree: str,
    round1_target_tree: str,
    diff_base: str,
    base_label: str,
) -> int:

    extra_rules_text = ""
    if args.rules:
        rules_path = Path(args.rules).expanduser().resolve()
        if rules_path.is_file():
            extra_rules_text = f"\n## 额外规范文件（{rules_path}）\n" + rules_path.read_text(encoding="utf-8")
        else:
            log(f"⚠️ 未找到额外规范文件: {rules_path}")

    spec_paths: list[Path] = []
    for raw_spec in args.spec:
        sp = Path(raw_spec).expanduser().resolve()
        if not sp.is_file():
            print(f"错误: 指定的 --spec 文件不存在: {sp}", file=sys.stderr)
            return 2
        spec_paths.append(sp)

    spec_section = ""
    if spec_paths:
        spec_list = "\n".join(f"- `{p}`" for p in spec_paths)
        spec_section = (
            "\n## 实施方案 / 需求文档（按需查阅）\n"
            f"{spec_list}\n"
            "- 仅在核对本分片涉及的业务契约、状态机、错误码或边界约定时按需查阅相关章节，**严禁通读无关章节**。\n"
        )

    ledger: dict[str, Any] = {
        "fixed": [],
        "wont_fix": [],
        "ask_human": [],
        "rounds": [],
    }
    warnings: list[str] = []

    current_tree = round1_target_tree
    prev_round_tree = diff_base
    rounds_run = 0
    stop_reason = "达到最大轮次上限"
    exit_code = 0

    review_schema = SCHEMAS_DIR / "review.schema.json"
    triage_schema = SCHEMAS_DIR / "triage.schema.json"

    for round_num in range(1, args.max_rounds + 1):
        rounds_run = round_num
        log(f"================ Round {round_num}/{args.max_rounds} ================")

        chunks, skipped_noise, skipped_tests = chunking.build_diff_chunks(
            repo_dir=repo_dir,
            from_ref=prev_round_tree,
            to_ref=current_tree,
            max_lines=args.chunk_max_lines,
            max_chars=args.chunk_max_chars,
            extra_excludes=tuple(args.exclude),
            include_tests=args.include_tests,
        )
        if not chunks:
            if skipped_tests and not args.include_tests:
                stop_reason = f"Round {round_num} 仅含 {len(skipped_tests)} 个测试文件改动（默认已跳过，如需评审请加 --include-tests），提前收敛"
            else:
                stop_reason = f"Round {round_num} 无可评审代码改动，提前收敛"
            log(stop_reason)
            break

        total_chunks = len(chunks)
        total_chunk_files = sum(len(c.files) for c in chunks)
        total_chunk_add = sum(c.added for c in chunks)
        total_chunk_del = sum(c.deleted for c in chunks)
        if skipped_tests:
            log(f"默认跳过 {len(skipped_tests)} 个测试文件（如需评审请加 --include-tests）")
        if skipped_noise:
            log(f"自动跳过 {len(skipped_noise)} 个二进制/噪音/排除文件")

        if round_num == 1:
            base_round_rules = (
                "## 本轮聚焦（Round 1 全量初审）\n"
                "- 全面审视本次变更的功能正确性、数据一致性、并发/事务隐患、安全问题及规范遵守情况。\n"
                "- 同样遵守“严禁凑数、给出具体触发路径”的原则。"
            )
        else:
            base_round_rules = (
                f"## 本轮聚焦（Round {round_num} 增量复审 — 严格收敛规则）\n"
                "- 下方 Diff 仅展示上一轮 Fixer 所做的修复改动。\n"
                "- **只检查两件事**：(1) 上一轮 `fixed` 中的问题是否真正修到位；(2) 修复过程是否引入了新的 P0/P1 Bug 或过度复杂代码。\n"
                "- **严格禁止**重提 Ledger 中已列在 `wont_fix` 或 `ask_human` 里的条目。\n"
                "- **严格禁止**在复审阶段发散新的风格类/脑洞类 P2 建议；如果没有新 Bug，请直接返回空 `findings` 和 `LGTM`。"
            )

        global_map_section = ""
        if total_chunks > 1:
            map_lines: list[str] = []
            for c_item in chunks:
                map_lines.append(
                    f"- [分片 {c_item.index}] {c_item.label} (+{c_item.added}/-{c_item.deleted}): "
                    + ", ".join(c_item.files)
                )
            map_text = "\n".join(map_lines)
            if len(map_text) > 6_000:
                map_text = map_text[:6_000] + "\n... [GLOBAL FILE MAP TRUNCATED] ..."
            global_map_section = (
                "\n### 全分支变更文件地图（仅供跨模块核对参考）\n"
                f"{map_text}\n"
            )

        chunk_prompts: dict[int, str] = {}
        for ch in chunks:
            if total_chunks > 1:
                shard_rules = (
                    f"\n## 分片评审边界（第 {ch.index}/{total_chunks} 片：{ch.label}）\n"
                    f"- 本轮共变更 {total_chunk_files} 个文件（+{total_chunk_add}/-{total_chunk_del} 行），已按目录/模块拆分为 {total_chunks} 片并行评审。\n"
                    f"- **你只负责评审下方本分片包含的 {len(ch.files)} 个文件**，其他分片由并发 Reviewer 负责。\n"
                    f"- **严控工具调用范围**：仅在需要核实本分片代码的直接调用方、接口签名或事务/并发约束时按需只读查阅直接依赖（可参考下方文件地图定位），**严禁**漫无目的遍历仓库或其他分片文件。"
                    f"{global_map_section}"
                )
            else:
                shard_rules = ""

            trunc_note = (
                "\n（注意：单文件 Diff 超长已截断，请仅对本分片涉及文件按需只读补充查阅）"
                if ch.truncated
                else ""
            )
            scope_note = f"本片变更统计（{len(ch.files)} 个文件，+{ch.added}/-{ch.deleted} 行）：{trunc_note}\n```\n{ch.stat}\n```"
            prompt_text = render_template(
                PROMPTS_DIR / "reviewer.md",
                {
                    "ROUND": str(round_num),
                    "ROUND_SPECIFIC_RULES": base_round_rules + shard_rules + spec_section + extra_rules_text,
                    "LEDGER_JSON": json.dumps(ledger, ensure_ascii=False, indent=2),
                    "DIFF_SCOPE_NOTE": scope_note,
                    "DIFF_CONTENT": ch.diff_text,
                },
            )
            chunk_prompts[ch.index] = prompt_text
            (run_dir / f"round-{round_num}-chunk-{ch.index}-prompt.md").write_text(
                prompt_text, encoding="utf-8"
            )

        # Step 1: Parallel read-only dual review (with sharding for large diffs)
        if total_chunks > 1:
            log(
                f"Step 1: 大改动自动拆分为 {total_chunks} 个分片并行评审 "
                f"({', '.join(reviewers)}，每模型并发上限 {args.chunk_workers}) ..."
            )
            for ch in chunks:
                log(f"  · 分片 {ch.index}/{total_chunks}: {ch.label} ({len(ch.files)} 文件, +{ch.added}/-{ch.deleted})")
        else:
            log(f"Step 1: 并行启动 Reviewer ({', '.join(reviewers)}) ...")

        semaphores = {rv: threading.Semaphore(args.chunk_workers) for rv in reviewers}
        per_rv_findings: dict[str, list[dict[str, Any]]] = {rv: [] for rv in reviewers}
        per_rv_summaries: dict[str, list[str]] = {rv: [] for rv in reviewers}
        per_rv_success_chunks: dict[str, int] = {rv: 0 for rv in reviewers}
        chunk_covered: dict[int, int] = {ch.index: 0 for ch in chunks}

        def _run_one(rv: str, ch: Any) -> Any:
            with semaphores[rv]:
                prompt_text = chunk_prompts[ch.index]
                if rv == "codex":
                    return adapters.run_codex_review(
                        repo_dir,
                        prompt_text,
                        review_schema,
                        args.codex_model,
                        args.codex_effort,
                        args.timeout,
                    )
                return adapters.run_agy_structured(
                    repo_dir,
                    prompt_text,
                    review_schema,
                    ("summary", "findings"),
                    args.agy_review_model,
                    "gemini",
                    args.timeout,
                )

        max_pool = max(1, len(reviewers) * min(args.chunk_workers, total_chunks))
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_pool) as pool:
            future_map = {
                pool.submit(_run_one, rv, ch): (rv, ch)
                for ch in chunks
                for rv in reviewers
            }

            for fut in concurrent.futures.as_completed(future_map):
                rv, ch = future_map[fut]
                res = fut.result()
                tag = f"{rv} [{ch.index}/{total_chunks}]" if total_chunks > 1 else rv
                if res.ok and res.data is not None:
                    raw_findings = res.data.get("findings", [])
                    per_rv_success_chunks[rv] += 1
                    chunk_covered[ch.index] += 1
                    per_rv_summaries[rv].append(res.data.get("summary", ""))
                    for item in raw_findings:
                        enriched = dict(item)
                        if total_chunks > 1:
                            enriched["id"] = f"C{ch.index}-{enriched.get('id', 'F')}"
                        per_rv_findings[rv].append(enriched)
                    log(
                        f"  ✓ {tag} 完成 ({res.duration_sec:.1f}s) — 发现 {len(raw_findings)} 条"
                        + (f": {res.data.get('summary', '')}" if total_chunks == 1 else f" ({ch.label})")
                    )
                    (run_dir / f"round-{round_num}-{rv}-chunk-{ch.index}.json").write_text(
                        json.dumps(res.data, ensure_ascii=False, indent=2), encoding="utf-8"
                    )
                else:
                    warn = (
                        f"Round {round_num} {tag} ({ch.label}) 评审失败 ({res.duration_sec:.1f}s): {res.error}"
                    )
                    log(f"  ✗ {warn}")
                    warnings.append(warn)
                    (run_dir / f"round-{round_num}-{rv}-chunk-{ch.index}-error.txt").write_text(
                        f"ERROR: {res.error}\n\nSTDOUT:\n{res.raw_stdout}\n\nSTDERR:\n{res.raw_stderr}",
                        encoding="utf-8",
                    )

        reviewer_outputs: dict[str, Any] = {}
        for rv in reviewers:
            if per_rv_success_chunks[rv] > 0:
                summaries = [s for s in per_rv_summaries[rv] if s and s != "LGTM"]
                merged_summary = "；".join(summaries[:5]) if summaries else "LGTM"
                reviewer_outputs[rv] = {
                    "summary": merged_summary,
                    "completed_chunks": f"{per_rv_success_chunks[rv]}/{total_chunks}",
                    "findings": per_rv_findings[rv],
                }
                if total_chunks > 1:
                    log(
                        f"  ▸ {rv} 汇总: 完成 {per_rv_success_chunks[rv]}/{total_chunks} 片，"
                        f"共发现 {len(per_rv_findings[rv])} 条原始意见"
                    )

        if not reviewer_outputs:
            stop_reason = f"Round {round_num} 所有 Reviewer 均调用失败，终止流程"
            log(stop_reason)
            exit_code = 1
            break

        uncovered_chunks = [ch for ch in chunks if chunk_covered.get(ch.index, 0) == 0]
        total_raw_findings = sum(len(v.get("findings", [])) for v in reviewer_outputs.values())
        if total_raw_findings == 0:
            if uncovered_chunks:
                missed = ", ".join(f"[{ch.index}] {ch.label}" for ch in uncovered_chunks)
                stop_reason = f"Round {round_num} 存在未成功覆盖的分片（{missed}），无法宣布 LGTM，终止流程"
                log(stop_reason)
                exit_code = 1
            else:
                stop_reason = f"Round {round_num} 评审全部 LGTM（0 问题），顺利收敛！"
                log(stop_reason)
            break

        # Step 2: Gemini 4 Triage / ROI Gate
        triage_timeout = max(args.timeout, 900) if total_raw_findings >= 20 else args.timeout
        log(f"Step 2: 启动 Gemini 4 ({args.agy_model}) 进行去重核实与 ROI 裁决（共 {total_raw_findings} 条原始意见，timeout={triage_timeout}s）...")
        triage_prompt = render_template(
            PROMPTS_DIR / "triage.md",
            {
                "ROUND": str(round_num),
                "SPEC_SECTION": spec_section,
                "LEDGER_JSON": json.dumps(ledger, ensure_ascii=False, indent=2),
                "REVIEWER_FINDINGS_JSON": json.dumps(reviewer_outputs, ensure_ascii=False, indent=2),
            },
        )
        triage_res = adapters.run_agy_structured(
            repo_dir=repo_dir,
            prompt=triage_prompt,
            schema_path=triage_schema,
            required_keys=("summary", "decisions"),
            model=args.agy_model,
            role_name="gemini-triage",
            timeout_sec=triage_timeout,
        )
        if not triage_res.ok or triage_res.data is None:
            warn = f"Round {round_num} Triage 裁决失败: {triage_res.error}"
            log(f"  ✗ {warn}")
            warnings.append(warn)
            (run_dir / f"round-{round_num}-triage-error.txt").write_text(
                f"ERROR: {triage_res.error}\n\nSTDOUT:\n{triage_res.raw_stdout}\n\nSTDERR:\n{triage_res.raw_stderr}",
                encoding="utf-8",
            )
            stop_reason = warn
            exit_code = 1
            break

        triage_data = triage_res.data
        (run_dir / f"round-{round_num}-triage.json").write_text(
            json.dumps(triage_data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        decisions = triage_data.get("decisions", [])
        to_fix = [d for d in decisions if d.get("verdict") in ("FIX", "SIMPLIFY")]
        wont_fix = [d for d in decisions if d.get("verdict") == "WONT_FIX"]
        ask_human = [d for d in decisions if d.get("verdict") == "ASK_HUMAN"]

        log(
            f"  ✓ Triage 完成 ({triage_res.duration_sec:.1f}s): "
            f"FIX/SIMPLIFY={len(to_fix)}, WONT_FIX={len(wont_fix)}, ASK_HUMAN={len(ask_human)}"
        )

        for item in wont_fix:
            ledger["wont_fix"].append({**item, "round": round_num})
        for item in ask_human:
            ledger["ask_human"].append({**item, "round": round_num})

        if not to_fix:
            stop_reason = f"Round {round_num} 经 ROI 裁决后无需要自动修复项，收敛结束！"
            log(stop_reason)
            break

        if args.dry_run:
            for item in to_fix:
                ledger["fixed"].append({**item, "round": round_num, "note": "dry-run 未执行修改"})
            stop_reason = "Dry-run 模式：已完成 Round 1 双审与 ROI 裁决（未修改代码）"
            log(stop_reason)
            break

        # Step 3: Gemini 4 Fixer (with hot-session resume on check-cmd retries + scoped Java Hook)
        log(f"Step 3: 启动 Gemini 4 ({args.agy_model}) 修复 {len(to_fix)} 条已批准项...")
        pre_fix_tree = snapshot_worktree_tree(repo_dir, git_dir)
        do_not_touch = ledger["wont_fix"] + ledger["ask_human"]

        def _normalize_hook_path(raw: str) -> str:
            p = raw.strip().split("#", 1)[0]
            if ":" in p and not p.startswith("/"):
                p = p.split(":", 1)[0]
            if p.startswith(("a/", "b/")):
                p = p[2:]
            return p.lstrip("./")

        hook_files_set = {
            norm for d in to_fix if d.get("file") for norm in (_normalize_hook_path(str(d["file"])),) if norm
        }
        extra_feedback = ""
        fixer_conv_id: str | None = None

        fix_succeeded = False
        max_check_attempts = 3 if args.check_cmd else 1
        for attempt in range(1, max_check_attempts + 1):
            if attempt > 1:
                # Expand hook scope to include any companion Java files edited during earlier retry attempts
                mid_tree = snapshot_worktree_tree(repo_dir, git_dir)
                changed_now = run_git(
                    repo_dir, ["diff", "--name-only", pre_fix_tree, mid_tree, "--", "*.java"], check=False
                ).stdout.splitlines()
                hook_files_set.update(p.strip() for p in changed_now if p.strip())
            if attempt > 1 and fixer_conv_id:
                fixer_prompt = (
                    "请继续修复上一轮的改动。不要扩大改动范围，不要触碰 DO_NOT_TOUCH 清单中的条目。\n\n"
                    f"{extra_feedback}\n\n"
                    "修复完成后简要列出修改的文件和改动摘要。"
                )
            else:
                fixer_prompt = render_template(
                    PROMPTS_DIR / "fixer.md",
                    {
                        "ROUND": str(round_num),
                        "APPROVED_FIXES_JSON": json.dumps(to_fix, ensure_ascii=False, indent=2),
                        "DO_NOT_TOUCH_JSON": json.dumps(do_not_touch, ensure_ascii=False, indent=2),
                        "EXTRA_FEEDBACK": extra_feedback,
                    },
                )
            fix_res = adapters.run_agy_fixer(
                repo_dir=repo_dir,
                prompt=fixer_prompt,
                model=args.agy_model,
                mode=args.fixer_mode,
                timeout_sec=args.timeout,
                conversation_id=fixer_conv_id,
                hook_files=sorted(hook_files_set) or None,
            )
            if fix_res.conversation_id:
                fixer_conv_id = fix_res.conversation_id
            (run_dir / f"round-{round_num}-fixer-attempt-{attempt}.txt").write_text(
                fix_res.raw_stdout or fix_res.raw_stderr, encoding="utf-8"
            )
            if not fix_res.ok:
                warn = f"Round {round_num} Fixer 失败: {fix_res.error}"
                log(f"  ✗ {warn}")
                warnings.append(warn)
                break

            resumed_tag = " [热续接]" if attempt > 1 and fixer_conv_id else ""
            log(f"  ✓ Fixer 完成{resumed_tag} ({fix_res.duration_sec:.1f}s)")

            if not args.check_cmd:
                fix_succeeded = True
                break

            check_timeout = args.check_timeout if args.check_timeout is not None else max(300, args.timeout)
            ok_check, check_out = run_check_command(repo_dir, args.check_cmd, timeout_sec=check_timeout)
            (run_dir / f"round-{round_num}-check-attempt-{attempt}.txt").write_text(
                check_out, encoding="utf-8"
            )
            if ok_check:
                log("  ✓ 编译/测试校验通过")
                fix_succeeded = True
                break

            log(f"  ✗ 校验失败 (attempt {attempt}/{max_check_attempts})，将错误反馈给 Fixer 自修...")
            extra_feedback = (
                f"## 编译/校验失败反馈（第 {attempt} 次重试）\n"
                f"执行 `{args.check_cmd}` 失败，请仅修复以下报错（不要扩大改动范围）：\n```\n{check_out}\n```"
            )

        post_fix_tree = snapshot_worktree_tree(repo_dir, git_dir)
        _, delta_diff, delta_add, delta_del = compute_diff(repo_dir, pre_fix_tree, post_fix_tree)
        changed_files_set = {
            p.strip()
            for p in run_git(
                repo_dir, ["diff", "--name-only", pre_fix_tree, post_fix_tree], check=False
            ).stdout.splitlines()
            if p.strip()
        }
        log(f"  本轮修复实际改动: +{delta_add} / -{delta_del} 行（{len(changed_files_set)} 个文件）")

        # Bloat guard
        budget = sum(max(int(d.get("max_allowed_lines", 0)), 5) for d in to_fix)
        bloat_limit = max(int(budget * args.bloat_multiplier), 40)
        if delta_add > bloat_limit:
            warn = (
                f"Round {round_num} 检测到改动偏大：新增 {delta_add} 行（预算 {budget} 行，警戒线 {bloat_limit} 行），"
                f"建议关注是否存在过度防御代码（本轮前快照: {pre_fix_tree}）。"
            )
            log(f"  ⚠️ {warn}")
            warnings.append(warn)

        has_delta = bool(delta_diff.strip())
        if fix_succeeded and has_delta:
            untouched_items: list[str] = []
            for item in to_fix:
                norm_target = _normalize_hook_path(str(item.get("file", "")))
                if norm_target and norm_target not in changed_files_set:
                    untouched_items.append(f"{item.get('id', '?')}({norm_target})")
                else:
                    ledger["fixed"].append({**item, "round": round_num})
            if untouched_items:
                warn = (
                    f"Round {round_num} 以下批准修复项的目标文件未被改动（未记为已修复，请核查是否漏修）: "
                    + ", ".join(untouched_items)
                )
                log(f"  ⚠️ {warn}")
                warnings.append(warn)
        ledger["rounds"].append(
            {
                "round": round_num,
                "pre_fix_tree": pre_fix_tree,
                "post_fix_tree": post_fix_tree,
                "delta_added": delta_add,
                "delta_deleted": delta_del,
                "fix_succeeded": fix_succeeded,
            }
        )
        (run_dir / "ledger.json").write_text(
            json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        if not fix_succeeded:
            stop_reason = (
                f"Round {round_num} 修复或校验未通过，提前停止（日志已自动保留；如需回滚本轮改动："
                f"git diff {pre_fix_tree} / git checkout {pre_fix_tree} -- .）"
            )
            log(stop_reason)
            exit_code = 1
            break

        if not has_delta:
            stop_reason = f"Round {round_num} Fixer 未产生实际代码改动，提前停止"
            log(stop_reason)
            break

        prev_round_tree = pre_fix_tree
        current_tree = post_fix_tree

    keep_run_dir = args.keep_logs or exit_code != 0
    report = build_report(
        run_dir=run_dir if keep_run_dir else None,
        base_ref=base_label,
        rounds_run=rounds_run,
        stop_reason=stop_reason,
        ledger=ledger,
        warnings=warnings,
        initial_tree=initial_tree,
    )
    if keep_run_dir:
        (run_dir / "report.md").write_text(report, encoding="utf-8")
        (run_dir / "ledger.json").write_text(
            json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    print("\n" + report)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
