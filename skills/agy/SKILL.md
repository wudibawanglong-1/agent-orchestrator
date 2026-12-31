---
name: agy
description: 用户要求调用 Antigravity CLI（agy）、Gemini 或 agy 托管模型（如 Flash、Carbon、Claude），把任务委派给 agy 探讨方案、处理任务或审查时，从当前会话交接上下文并取回执行结果。支持指定模型、热会话续接（--conversation）与临时 worktree 隔离。
argument-hint: "[--model <模型ID或简称>] [--conversation <会话ID>] [交给目标模型的任务]"
---

读取用户本轮请求和当前会话中的相关讨论。先整理交接指令，再调用封装脚本 `~/.agents/skills/agy/scripts/run_agy.sh` 执行委派。交接应包含实际目标、相关背景、已确认决策、待确认项、工作目录、操作范围和交付要求。用户说“当前任务”或未附带参数时，从当前讨论提取任务。保留会影响结果的原文、路径和关键细节，省略无关聊天及凭据。

委派沿用用户授权和项目规则。agy 会自动加载全局规则 `~/.gemini/AGENTS.md` 和项目里的 `AGENTS.md`，交接指令里不要复制项目或全局规则的原文，只写本次任务特有的约束：操作范围、权限、验收标准，以及当前会话里新确认、还没写进规则文件的决定。需要长期生效的规则，提醒用户补进 `~/.gemini/AGENTS.md`，不要靠交接指令传递。

## 模型选择

- 默认模型：`gemini-4-neon-high`。
- 用户或调度方（包括调用本技能的 AI）明确指定模型或推理深度时，改用对应模型。参数中的 `--model <值>` 或自然语言里的“用 xxx 模型”都算指定。
- 给的是完整模型 ID 时直接使用。给的是简称或档位（如 `flash`、`carbon`、`xhigh`、`opus`）时，先运行 `agy models` 查列表，映射到唯一的完整 ID。只改档位时，保留默认模型系列（如 `xhigh` → `gemini-4-neon-xhigh`）。
- 映射有歧义或列表里找不到时，列出候选向用户确认，不要静默回退到默认模型。
- 返回结果时注明实际使用的模型 ID 和 `conversation_id`。

## 调用（统一走 `run_agy.sh`）

`~/.agents/skills/agy/scripts/run_agy.sh` 默认启用 `--output-format json`，自动解析并输出 `conversation_id`、`status`、`duration_seconds`、`num_turns`、token 用量与 `result_file`，避免冷启动丢会话 ID。

```bash
~/.agents/skills/agy/scripts/run_agy.sh \
  --model 'gemini-4-neon-high' \
  --mode 'plan' \
  --cwd "$(pwd)" <<'DELEGATION_PROMPT'
请执行以下委派任务。
<交接指令>
DELEGATION_PROMPT
```

### 关键参数与最佳实践

1. **热会话续接（强烈推荐，避免重复冷启）**：
   - 首轮调用成功后，脚本会输出 `conversation_id=<uuid>`。
   - 同一模块/同一任务的**审查修复、追问、补改**，必须传 `--conversation <uuid>` 续接原会话复用热缓存，只给增量问题清单和精确文件路径，不要重开冷会话。
2. **模式与 Java Quality Hook 控制**：
   - 只读任务用 `--mode plan`（脚本会自动注入 `SKIP_JAVA_QUALITY_HOOK=1`，避免被工作区其他人的 Java 改动误拦）。
   - 改文件任务用 `--mode accept-edits`（不要使用 `auto`，除非用户明确要求）；未显式传 `--mode` 时，传 `--worktree` 会自动默认 `accept-edits`，传 `--conversation` 会自动继承该会话上次记录的模式，其余场景默认安全 `plan`。
   - 改非 Java 文件（如脚本/文档/前端）或共享工作区局部修改时，可显式传 `--skip-java-hook` 或 `--hook-files <路径1,路径2>` 限定检查范围。
3. **无感临时 Worktree 隔离（并行编码必用）**：
   - 当需要与其他任务并行改代码或边写边验时，传 `--worktree <批次名>`（可配合 `--base-ref HEAD`）。
   - 脚本会自动在临时目录创建隔离 worktree 并输出 `worktree_dir=` 与 `worktree_branch=`；后续 `/gpt` 验收直接 `--cwd "$worktree_dir"`，全部通过后用 `~/.agents/skills/orchestrator/scripts/worktree.sh land` 合回当前分支并自动清理。
4. **长交接与精简输出（防主控上下文膨胀）**：
   - 交接内容很长时先写盘再用 `--prompt-file <绝对路径>`（脚本对 >3500B 的提示词自动改用文件路径引导，不触及命令行长度限制）；需要把只读输出直接落盘时传 `--save-result <目标路径>`（仅 `exit=0` 且非空时原子写入并回显 `saved_result=`）。
   - 编码类任务应在交接指令末尾约束：**详细文件变更清单和说明写入指定文件（如 `$out_dir/summary.md`），最终回复控制在 20 行以内**（改动文件数、最小模块编译结果、偏离点/待决策项）。
   - 涉及 Java 编码时，允许 `/agy` 交卷前对**仅改动到的最小叶子模块**跑一次 `-Dmaven.test.skip=true compile` 消灭低级编译错，避免拖到下一轮验收返工。
5. **其他规则**：
   - 用带引号的 heredoc（`<<'DELEGATION_PROMPT'`）传交接指令，避免 shell 展开。
   - 不要加 `--disable-slash-commands`（会导致 `--mode plan` 只读保护失效）。
   - 仅在任务有明确时限时加 `--timeout <时长>`（默认不设超时，避免误杀大任务）；脚本自动输出 `total_tokens` 与 `failure_kind=ok|quota|network|timeout|error` 供主控决策熔断或接力。

## 等待与回收

调用可放在后台执行。保存命令返回的任务句柄，等待该次调用退出（支持事件回调的宿主直接等待完成通知，不支持的宿主按合理间隔检查状态，避免高频轮询）。工具等待超时但命令仍在运行时，继续等待，不要重复派发。重新派发前先确认原任务已结束，并检查是否已产生改动或其他副作用。

按 `exit`、`status` 和 `meta.json` 判断结果：
- 成功后读取 `result_file`（短结果直接带回；长结果只带回摘要 + `result_file` 绝对路径，按需分段读取），并记录 `conversation_id` 供后续修复续接。
- 若 `result_file` 为空或执行失败，查看同目录下的 `stderr.log` 与 `meta.json`，如实报告关键错误。若模型无效，报告 `agy models` 候选，不要静默换模型。
- 无需再续接且短结果已完整带回时清理 `result_dir`；需保留文件给用户或排查失败时保留目录。
