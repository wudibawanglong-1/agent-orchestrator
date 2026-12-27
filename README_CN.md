<div align="center">

# agent-orchestrator

**零框架、零 Hook 的多 Agent 隔离编排协议 + 工业级原子 Git Worktree 合入引擎（`worktree.sh`）+ 零依赖双模型 `review-loop` CLI。**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Zero Dependencies](https://img.shields.io/badge/Dependencies-Zero-success.svg)]()
[![CI](https://github.com/wudibawanglong-1/agent-orchestrator/actions/workflows/ci.yml/badge.svg)](https://github.com/wudibawanglong-1/agent-orchestrator/actions/workflows/ci.yml)

[English](README.md) | **简体中文** | [完整研发工作流](https://github.com/wudibawanglong-1/agent-dev-workflow) | [前段设计套件：prd-to-design](https://github.com/wudibawanglong-1/prd-to-design)

</div>

---

## 为什么做 `agent-orchestrator`？

1. **终结长会话压缩失忆**：实时 `STATE.md` 账本 + Git 真实状态交叉对账 + 系统提示词 1 句话，单窗口即可跨压缩自愈（实测 **4.9 小时无人值守交付 107 文件 / +30,044 行 / 0 合并冲突**）。
2. **绝不让 AI 给自己改作业**：无菌室异构验收在隔离 worktree 内拉起全新只读审稿人，**严禁喂编码方长自述**防谄媚；主控用 ≤30 行索引卡独立做 ROI 分诊，限修 2 轮防修崩。
3. **真正能安全合入的并行 Worktree**：613 行工业级 `worktree.sh`，内置原子 `land` 锁、死 PID 安全回收、多提交 cherry-pick 失败原子回滚、`--squash`、`--expect-head` 防受审漂移与基于 `git cherry` 的补丁等价 `prune`。
4. **治好 AI Code Review 越修越肿的死循环**：附带零依赖 `review-loop` Python CLI，用临时 `GIT_INDEX_FILE` + `git write-tree` 零污染快照、按模块分片 + 0 覆盖拒发 LGTM、`WONT_FIX` 不可变 `DO_NOT_TOUCH` 账本与 `1.8x` 膨胀熔断。

---

## 快速安装与体验

```bash
git clone https://github.com/wudibawanglong-1/agent-orchestrator.git
cd agent-orchestrator

# 1. 跑通真实临时 Git 仓库的 worktree 与 telemetry 单测
python3 -m unittest discover -s tests -v

# 2. 一键软链技能与 review-loop CLI
./install.sh

# 3. 在任意 Git 分支 30 秒干跑体验双模型 Review 闭环
review-loop --dry-run
```

在对话框调用：`/orchestrator <已封板的实施方案>` 或 `/review-loop`。
