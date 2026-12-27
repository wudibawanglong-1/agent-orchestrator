# 实时进度记录（唯一交接契约：原子覆写保持全文自洽，严禁残留过期尾部动作；恢复前先与 Git 对账）

- **状态**：`CONTINUE | DONE | FUSE | BLOCKED` | **已合入 SHA**：`<sha>` | 远端：`pushed | local_only | push_failed`
- **需求 / 仓库 / 分支**：`<id>` / `<repo>` / `<branch>`（`start_sha=<sha>`）
- **文档与计划**：`/tmp/orch-<id>/req.md`、`impl.md`、`common.md`（Plan/存量处置备注：`<简述>`）
- **已授权执行器与备选**：`coder=<runner/model>` | `reviewer=<runner/model>` | `fixer=<沿用 coder>` | 合法备选：`<无，故障即报阻塞 / 已授权清单>`
- **阻塞 / 待拍板**：`none | <精确问题、报告路径、保留 worktree 或解除条件>`

| 批次 | 状态 | 活跃 Worktree | Coder 会话 | Reviewer 会话 | 待修编号 / 落地 SHA & Push 备注 |
|---|---|---|---|---|---|
| B-01 | done | — | `<id>` | `<id>` | `<sha>` pushed |
| B-02 | reviewing | `/tmp/agent-wt/...` | `<id>` | `<id>` | 待分诊 `reports/B-02-verify.md` |
| B-03 | pending | — | — | — | 依赖 B-02 |

## 下一动作
1. （恢复时先核对 `git status`、`git log -n 3`、远端推送状态与活跃 worktree，确认与上表一致后再执行）
2. ...
