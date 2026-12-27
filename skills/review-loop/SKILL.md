---
name: review-loop
description: >-
  Run the automated dual-reviewer (Codex gpt-6.3-astra medium + Gemini 4 Neon High)
  code review -> ROI triage -> Gemini 4 fix -> incremental re-review loop via the
  local `review-loop` CLI tool. Use whenever the user asks to run review-loop,
  auto review-and-fix, multi-round code review loop, or mentions "review-loop",
  "自动review修复", "双审自动修", or "循环review".
---

# Review-Loop Skill

通过本地全局 CLI `~/.local/bin/review-loop` 自动执行 **Codex (`gpt-6.3-astra` medium) + Gemini 4 (`gemini-4-neon-high`) 并行双审 → ROI & 第一性原理裁决（拦截过度防御与脏兼容）→ Gemini 4 治本修复（编译重试热续接）→ 带账本增量复审（防补丁螺旋）** 闭环。

- 只读 Reviewer 与 Triage 自动注入 `SKIP_JAVA_QUALITY_HOOK=1`，避免被工作区 Java Hook 拦截或覆盖 Codex JSON 输出。
- Fixer 阶段自动按本轮批准修改的文件清单传入 `JAVA_QUALITY_HOOK_FILES` 白名单，并在 `--check-cmd` 失败重试时通过 `--conversation` 热续接。

## 触发与参数映射

从用户请求中提取参数并组装命令（默认在当前 Git 仓库根目录执行）：

- **循环轮次**：默认 `3` 轮（在 `/orchestrator` 跑完各批次后做最终全分支 Review 推荐 `--rounds 2`）；如果用户指定了轮次，传入 `--rounds <N>`。
- **对比基准**：默认 `origin/master`（自动取与 `HEAD` 的 `merge-base`；若无则回退 `origin/main` → `HEAD`）。只审未提交改动传 `--base HEAD`；指定其他分支/提交传 `--base <ref>`。
- **仅审已提交改动（防外部工作区噪音）**：如果工作区存在无关未提交/未跟踪噪音文件（或做最终分支验收），传入 `--committed-only`（首轮只审 `merge-base..HEAD`，后续复审仅对比本轮 Fixer 改动）。
- **实施方案 / PRD 参考**：如果用户提供了实施方案或 PRD 本地路径（如 `/tmp/orch-<ID>/impl.md`），传入 `--spec <path>`（可重复传多个；只传路径按需查阅，不全文内联进每个分片）。
- **只审不改**：用户说“先看看”、“dry-run”、“只审不改”时传入 `--dry-run`。
- **编译/测试门禁**：传入 `--check-cmd "<cmd>"`（Java 多模块推荐 `mvn -B -pl <modules> -am -DskipTests test-compile`；失败时自动提取 `[ERROR]`/`FAILURE` 关键报错并热续接修复）。
- **测试文件**：默认跳过测试文件；如需一并评审传 `--include-tests`。
- **额外短规范文件**：默认两家 CLI 自动读取仓库 `AGENTS.md`；短规范可传 `--rules <path>`（大文档务必用 `--spec`）。
- **保留过程日志**：默认跑完自动删除所有中间文件不占磁盘；仅当用户明确要求保留日志时加 `--keep-logs`。

## 推荐场景示例

```bash
# 场景 1：/orchestrator 跑完所有批次后的全分支最终 Review
review-loop --rounds 2 --committed-only \
  --spec /tmp/orch-<需求ID>/impl.md \
  --check-cmd "mvn -B -pl modules/order-service,apps/api-gateway -am -DskipTests test-compile"

# 场景 2：常规分支 3 轮双审自动修
review-loop --rounds 3
```

## 执行步骤

1. 按上方参数映射构造 `review-loop` 命令。
2. 调用终端执行该命令，等待其运行完成（多轮双审通常需要数分钟，命令自动在后台运行并在结束时通知你，不要手动轮询或提前中断）。
3. 读取 `review-loop` 最终输出的 **交付报告**，向用户精炼汇报：
   - 执行轮次与收敛状态；
   - ✅ **已自动修复 / 轻量兜底** 的条目；
   - ⏭️ **已自动拦截（避免过度防御）** 的条目及一句话理由；
   - ⚠️ 如有告警（如改动膨胀或某个 Reviewer 调用异常），明确提示；
   - ❓ 如果存在 **`ASK_HUMAN` 待拍板项**，按编号列出，询问用户哪些需要继续定向修改（用户确认后再由你按最小改动原则定向收尾）。

## 注意事项

- 不要在运行 `review-loop` 之前或之后擅自执行 `git commit` / `git push`（除非用户明确要求）。
- 默认不要传入 `--keep-logs`，保持磁盘零残留。
