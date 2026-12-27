---
name: gpt
description: 用户要求调用 Codex CLI（codex）、GPT 或 OpenAI 模型，把任务委派给 codex 做代码调研、线上排查、单测编写、编译验证、编码实现或代码审查，或直接要求「跑集成测试 / 集成测试 / integration test」（自动调 integration-test）、「环境验证 / 测试环境验证 / env verify」（自动调 env-verify）时，从当前会话交接上下文并取回执行结果。支持指定模型、推理深度、会话续接、Hook 控制与临时 worktree 隔离。
argument-hint: "[--model <模型ID>] [--effort <推理深度>] [--resume <会话ID>] [交给目标模型的任务]"
---

读取用户本轮请求和当前会话中的相关讨论。先整理交接指令，再调用封装脚本 `~/.agents/skills/gpt/scripts/run_gpt.sh` 执行委派。交接应包含实际目标、相关背景、已确认决策、待确认项、工作目录、操作范围和交付要求。用户说“当前任务”或未附带参数时，从当前讨论提取任务。保留会影响结果的原文、路径和关键细节，省略无关聊天及凭据。

委派沿用用户授权和项目规则。Codex 会自动加载自己的全局规则 `~/.codex/AGENTS.md` 和项目里的 `AGENTS.md`，交接指令里不要复制项目或全局规则的原文，只写本次任务特有的约束：操作范围、权限、验收标准，以及当前会话里新确认、还没写进规则文件的决定。需要长期生效的规则，提醒用户补进 `~/.codex/AGENTS.md`，不要靠交接指令传递。

## 模型选择

- 默认模型：`gpt-6.3-astra`，默认推理深度：`medium`。
- 用户或调度方（包括调用本技能的 AI）明确指定模型或推理深度时，改用对应值。参数中的 `--model <值>`、`--effort <值>`，或自然语言里的“用 xxx 模型”“推理深度调高”都算指定。只指定其中一项时，另一项保持默认。
- 推理深度常用取值为 `low`、`medium`、`high`、`xhigh`；“调高/深度思考”映射为 `high`，“最高”映射为 `xhigh`，“快速/轻量”映射为 `low`。
- 指定的模型 ID 不确定是否可用时，不要猜测改写；按原值调用，若报错则如实报告，不要静默回退到默认模型。
- 返回结果时注明实际使用的模型 ID、推理深度与 `session_id`。

## 调用（统一走 `run_gpt.sh`）

`~/.agents/skills/gpt/scripts/run_gpt.sh` 自动从 `stderr.log` 提取 `session_id` 和 `tokens_used`，写入 `meta.json` 并输出 `key=value` 摘要。

```bash
~/.agents/skills/gpt/scripts/run_gpt.sh \
  --model 'gpt-6.3-astra' \
  --effort 'medium' \
  --sandbox 'danger-full-access' \
  --cwd "$(pwd)" <<'DELEGATION_PROMPT'
<交接指令>
DELEGATION_PROMPT
```

### 关键参数与最佳实践

1. **Java Quality Hook 控制（防止只读/非 Java 任务被误拦、防止 `result.txt` 被覆盖）**：
   - `--sandbox read-only` 时脚本自动注入 `SKIP_JAVA_QUALITY_HOOK=1`。
   - **重要**：凡是**只读代码审查、只读 L1 集成测试验证、线上数据/Nacos/XXL-Job 排查、生成非 Java 脚本（如 Mongo DMS/SQL/Shell）**，即使因为需要联网/外部工具而使用 `--sandbox danger-full-access` 或 `workspace-write`，也**必须显式传 `--skip-java-hook`**！否则 Codex Stop Hook 会扫描工作区并行改动并覆盖 `--output-last-message` 的 `result.txt`。
   - 只有当本轮 Codex 需要**实际编写/修改 Java 代码或单测**时才保留 Hook，并在共享工作区下配合 `--hook-files <文件或目录前缀>`（或直接在独立 worktree 内运行）。
   - **避免 Stop Hook 产生多余 `style:` 提交**：Java 编码交接时默认约束——使用 `--worktree` 时不在 worktree 内提前 `git commit`（交由 `worktree.sh land` 统一提交）；非 worktree 场景若本轮已 commit 后又被 Stop Hook 触发格式/注释修补且尚未 push，用 `git commit --amend --no-edit` 合回原提交，不另开 `style:` 提交。
2. **双输出协议（防信息失真 & 主控上下文膨胀）**：
   - 代码审查、实施方案 diff、验收测试、线上排查类任务，**必须要求 Codex 把完整报告写入固定绝对路径文件**（如 `$report_path`），而**最终回复（`result.txt`）只保留 10~15 行精简结论**：编译/测试通过数、P0/P1/P2 计数、是否偏离方案、完整报告路径。使用 `--sandbox read-only` 时改由调用方转存 `result_file`，不要求模型写盘。
   - 做 Code Review 时，明确要求 Codex 直接读取 `git diff` 与真实源码文件，不依赖调度方转述。
3. **热会话续接与隔离 Worktree**：
   - 首轮结束后脚本输出 `session_id=<uuid>`；同任务增量复审/追问直接传 `--resume <uuid>`（脚本自动走 `codex exec resume` 并省略不兼容的 `--sandbox`）。
   - 验收 `/agy` 在临时 worktree 里的改动时，直接传 `--cwd "$worktree_dir"`，在隔离目录中编译、补单测、审查，完全不干扰主工作区。
   - 当 `/gpt` 自己负责非核心编码或独立脚本且需并行时，可传 `--worktree <批次名>` 隔离执行。
4. **其他选项**：
   - 按授权选择沙箱：联网/外部排查/Maven 编测用 `danger-full-access`；仅改本地文件不需联网用 `workspace-write`；严格只读无网络用 `read-only`。
   - 非 Git 目录脚本会自动补充 `--skip-git-repo-check`（并默认跳过 Java Hook）；无需持久化历史可加 `--ephemeral`；默认不设超时（有明确时限时可加 `--timeout <时长>`），并自动输出 `failure_kind=ok|quota|network|timeout|error`。
   - 用带引号的 heredoc（`<<'DELEGATION_PROMPT'`）或 `--prompt-file <路径>` 传交接指令。

## 快捷路由

- 用户简称“gpt 6.3”/“6.3”时映射为 `--model 'gpt-6.3-astra'`（`mid` 映射为 `--effort 'medium'`；常规跑已知脚本、R2+ 定向复测、冒烟检查、`--resume` 追问等无需重推理任务默认用 `--effort 'low'`）；`run_gpt.sh` 自动挂载精简 profile `exec-lean` 屏蔽桌面/浏览器/Playwright MCP 以降低每轮固定 Token 开销（确需浏览器插件时传 `--profile none`）。
- 用户要求生成/编写测试用例（如「生成测试用例」「写用例」「gen test case」）→ 交接指令必须显式要求使用 `$gen-test-case`（`~/.codex/skills/gen-test-case/SKILL.md`），固定加 `--skip-java-hook`（只读代码仓、不改代码），**严禁在交接指令里手写压缩条数或强制 1:1 压扁为粗粒度方案编号**，直接按 `$gen-test-case` 的双源取证与原子拆分标准输出文档及配套测试矩阵。
- 仓库或团队专属测试/发布路由（如 L1 集成测试、L2 环境验证、上线文档等）通过本地 `AGENTS.md` 扩展配置生效，保持本通用委派技能与具体业务仓解耦。

## 等待与回收

调用可放在后台执行。保存命令返回的任务句柄，等待该次调用退出，工具等待超时但命令仍在运行时继续等待，不要重复派发。重新派发前先确认原任务已结束并核对副作用。

按 `exit`、`meta.json` 判断结果：
- 成功后优先检查任务指定的独立报告文件和 `result_file`；短结论直接带回，长报告只带回摘要与绝对路径，按需分段读取。
- 若 `result_file` 缺失、为空或执行失败，补充查看 `stdout.log` 和 `stderr.log`，如实报告关键错误，不静默换模型。
- 短结果已完整带回且无需保留产物时清理 `result_dir`；失败或需保留文件给用户时保留目录。
