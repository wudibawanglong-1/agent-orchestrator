---
name: gpt
description: 用户要求调用 Codex CLI（codex）、GPT 或 OpenAI 模型，把任务委派给 codex 做代码调研、线上排查、单测编写、编译验证、编码实现、代码审查、测试用例生成、L1 集成测试、L2 环境验证或上线文档核查时，从当前会话交接上下文并取回执行结果。支持指定模型、推理深度、会话续接、Hook 控制与临时 worktree 隔离。
argument-hint: "[--model <模型ID>] [--effort <推理深度>] [--resume <会话ID>] [交给目标模型的任务]"
---

读取用户本轮请求与当前会话讨论，整理交接指令后调用 `~/.agents/skills/gpt/scripts/run_gpt.sh` 执行委派。交接应包含目标、背景、已确认决策、待确认项、工作目录、操作范围与交付要求；保留关键路径与细节，省略无关聊天与凭据。

Codex 会自动加载 `~/.codex/AGENTS.md` 与项目 `AGENTS.md`，交接指令不要复制通用规则原文，只写本次任务特有约束与新确认决策。

## 模型选择

- 默认模型：`gpt-6.3-astra`，默认推理深度：`medium`（`low` / `medium` / `high` / `xhigh`）。
- 显式指定模型或推理深度时按原值透传，不确定可用时绝不猜测改写，报错如实反馈，不静默回退默认模型。
- 简称映射：“gpt 6.3”/“6.3” → `gpt-6.3-astra`；`mid` → `medium`；已知脚本、冒烟或简单追问默认 `--effort low`（高风险并发/资金问题复审不因 R2+ 降档）。
- 返回结果时注明实际模型 ID、推理深度与 `session_id`。

## 调用（统一走 `run_gpt.sh`）

`run_gpt.sh` 自动挂载精简 profile `exec-lean`（屏蔽重型桌面/浏览器 MCP，确需浏览器时传 `--profile none`），提取 `session_id` 与 `tokens_used` 写入 `meta.json` 并输出 `key=value` 摘要。

```bash
~/.agents/skills/gpt/scripts/run_gpt.sh \
  --model 'gpt-6.3-astra' \
  --effort 'medium' \
  --sandbox 'danger-full-access' \
  --cwd "$(pwd)" <<'DELEGATION_PROMPT'
<交接指令>
DELEGATION_PROMPT
```

### 关键参数与纪律

1. **沙箱与 Java Quality Hook 控制**：
   - **纯静态代码审查**强制传 `--sandbox read-only`（脚本自动注入 `SKIP_JAVA_QUALITY_HOOK=1`；可传 `--save-result <路径>` 由脚本原子落盘）。
   - 凡**只读 L1 验证、L2 环境验证、线上排查、测试用例生成、上线文档核查或非 Java 脚本**，即使因需联网/工具使用 `danger-full-access` 或 `workspace-write`，也**必须显式传 `--skip-java-hook`**，防止 Stop Hook 扫描无关改动并覆盖 `result.txt`。
   - 仅当本轮实际编改 Java 代码/单测时保留 Hook，共享工作区配合 `--hook-files`（或用 `--worktree` 隔离，worktree 内不提前 `git commit`）。
2. **双输出协议**：可写沙箱的审查/验收/排查任务要求 Codex 将完整报告写入指定绝对路径，`result.txt` 仅留 10～15 行摘要（通过数、P0/P1/P2 计数、报告路径）；`--sandbox read-only` 时严禁要求 Codex 自行写盘，直接传 `--save-result <目标路径>`（仅 `exit=0` 且非空时原子写入并回显 `saved_result=`）。Code Review 必读真实 `git diff` 与源码，不依赖转述。
3. **热会话续接与隔离**：同任务增量追问/复审传 `--resume <session_id>`（禁与 `--worktree` 混用，且**严禁复用编码会话充当独立验收审官**）；验收独立 worktree 直接传 `--cwd "$worktree_dir"`。非 Git 目录自动补 `--skip-git-repo-check`。

## 快捷路由与测试/发布契约

- **测试用例生成（`$gen-test-case`）**：用户要求生成/扩写测试用例 → 显式指定 `$gen-test-case`，固定 `--skip-java-hook`（只读代码仓），严禁手动压缩条数或强制 1:1 压扁为粗粒度方案编号；可执行矩阵强制使用纯数字 `TC-<digits>` 编号，域/模块放独立列，并校验解析 ID 集合 == 计划 ID 集合。
- **统一临时测试产物交接与三段闭环路径**：跨技能共享的临时产物统一落在 `<test_dir_root>/<deliverable_id>/{context-pack.md,matrix.md,matrix.baseline.md,surefire-reports/,l3-manifest.json}`（默认 `/tmp/flow-test/<deliverable_id>/`，仓库或本地适配规则可覆盖根目录），严禁污染 Git 工作区。同一窗口内连续委派「`$gen-test-case` → L1 集成测试 → L2 环境验证」时，首次用例校验通过即留存冻结快照 `matrix.baseline.md`（仅需求/方案变更或人工确认后刷新），Agy 沿用同一 `<deliverable_id>` 目录把 `context-pack.md`、`matrix.md`、`matrix.baseline.md`、L1 产出的 Surefire 目录及飞书用例文档 URL 串联透传给下一个 GPT，使 L2 直接跑合并 `matrix-report --matrix ... --events ... --l1 ... [--baseline-matrix ...] --require-pass`，并在过泄敏检查（如 `check-leak`）后按需将验收摘要回写飞书用例文档。
- **L1 / L2 测试与门禁规则（唯一规则归属点）**：
  - 本地 L1 集成测试与 L2 测试环境验证按仓库 `AGENTS.md` / 本地适配技能路由执行；并行跑 L1/L2 前先执行 0-Token 预检与上下文打包，预检阻塞直接回报不拉起执行器；同工作目录禁并行多个 `mvn`，共享测试容器跨 worktree 必须串行；共享测试环境 CI 严禁直接构建个人特性分支（必先合入共享 `test` 分支且禁反向合回）。
  - **L2 放行判据**：不在此重复定义，统一遵照项目测试适配器及 `/flow` 交付契约（核心原则：`matrix-report --require-pass` 且 `UNKNOWN == 0`、无基线降级/删行；且须同时满足交付内容一致的 `verified_code_sha` 为 `deploy_sha` 祖先、具备将镜像构建记录关联到 `deploy_sha` 的可追溯证据，以及 `verify_service_rollout` 实证在线 Pod 全部 Ready 且单版本无混跑——单凭构建日期或分支 HEAD 位置不足以放行）。
- **上线文档与发版前置核查**：路由至本地 release-doc 技能时固定 `--skip-java-hook`、严格只读；**多仓库联动需求支持同时传入额外仓库路径**，合并盘点跨仓 `git diff`、发布顺序与环境配置。

## 等待与回收

后台调用等待自然退出，不重复派发；按 `exit` 与 `meta.json` 判断结果。短结果直接带回并清理 `result_dir`，长报告带回摘要与绝对路径，失败如实报告 `stderr.log` 关键错误。
