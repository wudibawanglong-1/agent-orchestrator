# Orchestrator 运维与排障参考（按需读取）

仅在需要执行器调用示例、遇到合入异常（多 commit / 未跟踪文件 / `exit=3` / `exit=4`）、worktree 房务清理或查看运行统计时读取本文件。

## 零、默认执行器调用速查（具体模型与参数以各技能文档为准）

- **`coder`（隔离编码）**：调用对应技能脚本并传 `--worktree <batch>` 与 `--prompt-file <card>`（默认 `/agy`：`~/.agents/skills/agy/scripts/run_agy.sh --worktree <batch> --mode accept-edits --prompt-file <card>`；切换 `/gpt`：`~/.agents/skills/gpt/scripts/run_gpt.sh --worktree <batch> --prompt-file <card>`）。
- **`reviewer`（全新独立只读验收）**：
  - **严禁复用 `coder` 会话**：绝不允许对 `coder` 会话执行 `--resume` 或 `--conversation` 充当独立 `reviewer`，验收必须新开干净独立会话。
  - **纯静态代码审查（强制真只读沙箱）**：走 `/gpt` 必须显式传 `--sandbox read-only`（脚本自动跳过 Java Hook；由主控将 `result_file` 转存为 `reports/<batch>-verify.md`）：
    `~/.agents/skills/gpt/scripts/run_gpt.sh --model gpt-6.3-astra --effort medium --sandbox read-only --cwd "<wt>" --prompt-file <card>`
    （切换 `/agy`：`~/.agents/skills/agy/scripts/run_agy.sh --mode plan --cwd "<wt>" --prompt-file <card>`）。
  - **需在 worktree 内执行构建/单测的验收**：仅当审查必须写 `target/` 或拉依赖跑测时，才放宽为 `--sandbox workspace-write --skip-java-hook`（需联网时 `danger-full-access --skip-java-hook`），并保持源码文件严格只读。
- **`fixer`（热会话修复）**：原 worktree 续接（`run_agy.sh --conversation <cid> --cwd "<wt>"` 或 `run_gpt.sh --resume <sid> --cwd "<wt>"`，禁配 `--worktree`）；过重时省略续接参数原地开干净新会话。

## 一、`worktree.sh land` 边界与异常处理

- **脏文件与多 commit 守卫**：`land` 在 `git add -A` 前打印未跟踪文件清单；若 `<wt>` 内误提前 commit 导致多条提交，传 `--squash` 压成单个 `--message` 提交。
- **锁定验收版本（仅显式 commit 模式）**：验收后已显式提交且工作区干净时，可传 `--expect-head <verified_sha>` 锁定合入版本；默认未提交模式下勿传（会因工作区脏返回 `exit=2`）。
- **主仓未跟踪文件放行**：草稿类未跟踪文件可传 `--allow-untracked` 放行（若 `cherry-pick` 将覆盖同名文件，git 仍会拒绝并返回 `exit=4`）。
- **`exit=3`（冲突）收口**：进入 `<wt>` 执行 `git rebase <target_branch>` 解冲突（勿 `git merge`）→ 重跑编译验证 → 重跑 `worktree.sh land`。5 分钟内能读完的冲突由主控直解，涉及业务语义再开 `fixer`。
- **`exit=4`（非冲突 git/push 失败）**：`<wt>` 保留不删；若输出 `landed=ok` 且 `pushed=failed`，**切勿重跑 `land`**，直接在主仓 `git push`（远端领先先 `git pull --rebase`），成功后执行 `worktree.sh remove --repo "<main_repo>" --worktree "<wt>"`；其他错误先跑 `worktree.sh status --worktree "<wt>"`。

## 二、Worktree 房务命令

脚本路径：`~/.agents/skills/orchestrator/scripts/worktree.sh`

- `status --worktree <wt>`：查看分支、领先提交、脏文件与 diff stat。
- `list --repo <repo>`：列出所有活跃 `wt/*` worktree。
- `prune --repo <repo> [--force]`：清理已合并的孤儿 `wt/*` 分支（兼容 `cherry-pick`；未合并需 `--force`）。
- `remove --worktree <wt>`：显式销毁单个 worktree 及分支。
- **锁自愈**：全局锁残留死 PID 时脚本自动接管（`Reclaimed stale land lock` 属正常自愈）。

## 三、统计指标（持久化 SQLite）

- 默认落盘 `${ORCH_METRICS_DB:-$HOME/.local/share/agent-orch/metrics.sqlite}`，由 `run_agy.sh` / `run_gpt.sh` 自动调用 `STATS_BIN` 写入（首次使用默认路径且新库不存在时，自动从 `/tmp/orch-metrics.sqlite` 单次拷贝迁移历史记录，保留旧库只读兼容）。
- 查看汇总：`python3 ~/.agents/skills/orchestrator/scripts/orch_stats.py summary`
- 清空统计：`python3 ~/.agents/skills/orchestrator/scripts/orch_stats.py clear`

## 四、安全边界自适应换窗与退出契约

供外层接力控制器（如 `/flow deliver`）无头推进长任务，不设波次/批次上限，以按 `(deliverable_id, repo)` 显式解析的 `<orch_dir>/STATE.md` 为唯一交接契约：

- **窗口拉起**：`run_agy.sh --mode accept-edits --cwd "<main_repo>" --prompt-file <relay_card>`，显式传入 `<orch_dir>`、本次 `relay_id`、冻结 `impl.md`（同 SHA 附 `baseline.md` / `pre-impl-hazards.md`）与 `STATE.md`。默认同窗推进，执行期保持 `checkpoint: RUNNING`，仅在安全边界（worker 全回收、Git 与 `STATE.md`/`common.md` 同步、不打断修复）或终态退出前原子覆写 `checkpoint: FINAL`（匹配当前 `relay_id`）。
- **`STATE.md` 顶层 `状态`**（写 `checkpoint: FINAL` 时须与 `relay_id`、`已合入 SHA`、`冻结方案版本`、批次表、`下一动作`、`阻塞/待拍板` 100% 自洽，禁留过期尾部动作）：
  - `CONTINUE`：已完成批次均已 `land`、无孤儿 worktree，外层直接拉起下一全新 `run_agy.sh` 指向同一 `STATE.md`。
  - `DONE`：全部编码批次已 `land`（并按要求 push），外层进收尾交付。
  - `FUSE`：Plan/契约冲突、同根因 2 轮未收敛或高危确认，问题与报告路径写入 `阻塞/待拍板` 立即退出交用户。
  - `BLOCKED`：环境/权限/依赖/额度受阻，保留 worktree 路径与解除条件于 `STATE.md` 退出（不扣修复轮次）。
