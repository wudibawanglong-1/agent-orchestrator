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

通过本地全局 CLI `~/.local/bin/review-loop` 执行 **Codex (`gpt-6.3-astra` medium，存在 `exec-lean` 时自动启用) + Gemini 4 (`gemini-4-neon-high`) 并行双审 → ROI & 第一性原理裁决 → Gemini 4 治本修复 → 增量复审** 闭环。

- **定位边界**：编码阶段的分批实现与修复闭环由 `/orchestrator` 独占；`review-loop` 仅作为**合入后 / 提 MR 前的可选全分支抛光**，**禁止自动叠加**在 `/orchestrator` 批次或收尾流程之上（仅在用户明确要求时运行）。
- **工作区洁净纪律（Clean-Tree Hygiene）**：运行前先核对 `git status`，确保工作区无无关脏改动；若存在无关未提交/未跟踪文件，必须传 `--committed-only`（或先隔离/清理）防止外部噪音污染评审基准。
- 只读 Reviewer 与 Triage 自动注入 `SKIP_JAVA_QUALITY_HOOK=1`；Fixer 按批准修改文件白名单注入 `JAVA_QUALITY_HOOK_FILES` 并在 `--check-cmd` 失败时 `--conversation` 热续接。

## 参数映射（默认当前 Git 仓库根目录）

- **轮次**：默认 `3` 轮（合入后全分支抛光推荐 `--rounds 2`）；用户指定传 `--rounds <N>`。
- **对比基准**：默认 `origin/master`（自动取 `merge-base`，回退 `origin/main` → `HEAD`）；仅审未提交改动传 `--base HEAD`。
- **仅审已提交改动**：工作区含无关噪音或做最终分支验收必传 `--committed-only`。
- **实施方案 / PRD 参考**：传 `--spec <path>`（可重复，按需查阅不全文内联）。
- **只审不改**：传 `--dry-run`。
- **编译/测试门禁**：传 `--check-cmd "<cmd>"`（如 `mvn -B -pl <modules> -am -DskipTests test-compile`）。
- **测试文件 / 额外短规范 / 日志**：含测试传 `--include-tests`；短规范传 `--rules <path>`；默认自动清零中间文件（仅明确要求时传 `--keep-logs`）。

## 示例

```bash
# 合入后 / 提 MR 前全分支可选抛光
review-loop --rounds 2 --committed-only \
  --spec /tmp/orch-<需求ID>/impl.md \
  --check-cmd "mvn -B -pl modules/order-service,apps/api-gateway -am -DskipTests test-compile"

# 常规分支 3 轮双审自动修（先确认工作区干净）
review-loop --rounds 3
```

## 执行与汇报

1. 检查工作区洁净度（有无关脏改动自动补 `--committed-only`），按参数映射构造并运行 `review-loop`，等待后台自然完成（不轮询、不提前中断）。
2. 读取最终交付报告，精炼汇报：执行轮次与收敛状态、✅ 已自动修复项、⏭️ 已拦截过度防御项、⚠️ 告警，以及 ❓ `ASK_HUMAN` 待拍板项（由用户确认后再定向处理）。
3. 除非用户明确要求，运行前后严禁擅自 `git commit` / `git push`，默认不传 `--keep-logs`。
