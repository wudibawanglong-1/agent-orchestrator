# Orchestrator 运维与排障参考（按需读取）

仅在需要执行器调用示例、遇到合入异常（多 commit / 未跟踪文件 / `exit=3` / `exit=4`）、worktree 房务清理或查看运行统计时读取本文件。

## 零、默认执行器调用速查（具体模型与参数以各技能文档为准）

- **`coder`（隔离编码）**：调用对应技能脚本并传 `--worktree <batch>` 与 `--prompt-file <card>`（默认走 `/agy`：`~/.agents/skills/agy/scripts/run_agy.sh --worktree <batch> --mode accept-edits --prompt-file <card>`；若切换 `/gpt`：`~/.agents/skills/gpt/scripts/run_gpt.sh --worktree <batch> --prompt-file <card>`，权限服从运行环境）。
- **`reviewer`（独立只读验收）**：**必须新开独立会话**，传 `--cwd "<wt>"` 与只读/跳过写态 Hook 参数（默认走 `/gpt` `gpt-6.3-astra` `medium`：`~/.agents/skills/gpt/scripts/run_gpt.sh --model gpt-6.3-astra --effort medium --cwd "<wt>" --skip-java-hook --prompt-file <card>`；若切换 `/agy`：`~/.agents/skills/agy/scripts/run_agy.sh --mode plan --cwd "<wt>" --prompt-file <card>`）。
- **`fixer`（热会话修复）**：原 worktree 续接（`run_agy.sh --conversation <cid> --cwd "<wt>"` 或 `run_gpt.sh --resume <sid> --cwd "<wt>"`，禁配 `--worktree`）；过重时省略续接参数原地开干净新会话。

## 一、`worktree.sh land` 边界与异常处理

- **脏文件与多 commit 守卫**：`land` 在 `git add -A` 前会打印本次纳入的未跟踪文件清单（便于核对无垃圾文件）；若 `<wt>` 内已有预先提交（如 `coder` 误提前 commit）导致待合入多条提交或 `--message` 被忽略，会打印告警与 commit 列表，传 `--squash` 可连同工作区改动一键压成单个 `--message` 提交。
- **锁定验收版本（仅显式 commit 模式）**：若验收后已在 `<wt>` 显式提交且工作区干净，可传 `--expect-head <verified_sha>` 锁定合入版本（防止验收后又被动过）；默认不提前 commit 模式下勿传，否则会因工作区脏返回 `exit=2`。
- **主仓未跟踪文件放行**：`land` 要求主仓工作区干净；你自己的草稿类未跟踪文件可传 `--allow-untracked` 放行（`cherry-pick` 若真要覆盖同名文件，git 仍会拒绝并返回 `exit=4`）。
- **`exit=3`（冲突）收口路径**：
  1. 主控进入 `<wt>`，执行 **`git rebase <target_branch>`** 解冲突（保持线性提交，勿 `git merge`）。
  2. 重跑编译验证。
  3. 重新执行 `worktree.sh land`（脚本按 `target_branch..wt_head` 精确重放，不会重复挑入已有提交）。
  4. **原则**：只要冲突能在 5 分钟内读完就主控自己解，不要为解冲突开 `fixer` 会话；仅在涉及业务语义无法判断时才开。
- **`exit=4`（非冲突的 git/push 失败）**：`<wt>` 保留不删，先看返回输出区分两种情况：
  - **已落地仅 push 失败（`landed=ok` 且 `pushed=failed`）**：提交已 `cherry-pick` 到主仓，**切勿重跑 `land`**（否则会因 SHA 变化重复挑入导致空提交或冲突）；直接在主仓 `git push`（若远端领先报 non-fast-forward，先 `git pull --rebase` 再推），成功后执行 `worktree.sh remove --repo "<main_repo>" --worktree "<wt>"`。
  - **其他 git 错误（`landed=error` 或锁超时）**：执行 `worktree.sh status --worktree "<wt>"` 看现场后再处理。

## 二、Worktree 房务命令

脚本路径：`~/.agents/skills/orchestrator/scripts/worktree.sh`

- `status --worktree <wt>`：查看分支、领先提交、脏文件与 diff stat。
- `list --repo <repo>`：列出所有活跃 `wt/*` worktree。
- `prune --repo <repo> [--force]`：收工或失败后清理已合并的孤儿 `wt/*` 分支（基于 `git cherry` 识别等价补丁，兼容 `cherry-pick` 合入；未合并的保留，传 `--force` 才删）。
- `remove --worktree <wt>`：显式销毁单个 orchestrator 管理的 worktree 及分支。
- **锁自愈**：`land` 的全局锁若因进程被强杀残留，脚本会自动识别死 PID 并接管；日志中出现 `Reclaimed stale land lock` 属正常自愈。

## 三、统计指标（`/tmp/orch-metrics.sqlite`）

- 轻量指标存 `/tmp/orch-metrics.sqlite`，由 `run_agy.sh` / `run_gpt.sh` 在每次调用后通过 `STATS_BIN` 自动写入（切换自定义执行器时需接上该调用，否则统计会静默中断）。
- 查看汇总：
  ```bash
  python3 ~/.agents/skills/orchestrator/scripts/orch_stats.py summary
  ```
- 清空统计：
  ```bash
  python3 ~/.agents/skills/orchestrator/scripts/orch_stats.py clear
  ```
