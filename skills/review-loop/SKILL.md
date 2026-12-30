---
name: review-loop
description: >-
  Main-controller orchestrated 1-5 round dual-model code review loop: each round
  spawns fresh independent read-only `/agy` (Gemini 4 Neon High) and `/gpt`
  (Codex gpt-6.3-astra medium) reviewers to avoid context pollution, with large-diff
  risk stratification (Tier 1 core vs Tier 2 boilerplate, tests & R100 renames skipped
  by default) and `/flow` headless delivery compatibility. Use whenever the user asks
  to run review-loop, auto review-and-fix, multi-round code review loop, or mentions
  "review-loop", "自动review修复", "双审自动修", or "循环review".
argument-hint: "[--rounds 1..5] [--base <ref>] [--committed-only] [--spec <path>] [--check-cmd <cmd>] [--dry-run]"
---

# Review-Loop Skill（主控编排 · 每轮全新双审 · 零阻塞收敛）

当前窗口作为**唯一主控与 ROI 裁决官**，编排 **1~5 轮（默认上限 3 轮）**异构双审闭环：每轮并行启动**全新独立只读** `/agy` + `/gpt` 避免上下文污染与锚定偏见，由主控结合当前业务上下文与源码查证做第一性原理裁决与定向修复，**一旦阻塞项清零立即收敛结束**。

## 定位边界与铁律

- **不与 `/orchestrator` 叠加**：编码分批实现与修复闭环由 `/orchestrator` 独占；`review-loop` 仅在用户显式调用，或 `/flow deliver` 主控判定**改动大/跨模块耦合高、存在未批审增量**且尚未过终审时运行（常规已逐批独立 `/gpt` 验收全绿的变更直接跳过）。
- **零台账耦合（适配 `/flow` 硬不变量）**：本技能 **100% 独立可单跑、严禁读写飞书台账**；被 `/flow deliver` 拉起时仅按边界契约收发输入/输出。
- **Reviewer 每轮必开新**：双审调用**严禁**传 `--conversation` / `--resume`；每轮都是无历史包袱的全新只读会话（`agy --mode plan` 与 `gpt --sandbox read-only`，脚本自动注入 `SKIP_JAVA_QUALITY_HOOK=1`）。
- **测试文件默认跳过**：测试文件（`src/test/**`、`*Test.java`、`*_test.*`、`*.spec.*`）及 `R100` 纯重命名、二进制/锁文件默认 0-Token 跳过，不污染双审上下文；仅在核查核心事务/Lua/索引测试保真度时按需点查，或显式传 `--include-tests`。
- **防补丁螺旋**：R2+ 仅审**上轮修复的精确增量 Diff** 并附带精简 `ledger.md`（明令禁重提 `WONT_FIX` / `ASK_HUMAN`，禁发散新 `P2`）。
- **严禁擅自提交**：除非用户或外层 `/flow` 收尾流程明确要求，运行前后禁止 `git commit` / `git push`。
- **静默后台兜底**：若用户显式要求“脱离当前窗口后台无人值守跑”，再回退调用独立 CLI `~/.local/bin/review-loop`。

## 参数映射

- **最大轮次**：支持 `1~5` 轮，默认 `3` 轮（合入后/提测前全分支终审推荐 `2` 轮）；零阻塞项提前结束。
- **对比基准**：默认 `origin/master`（自动取 `merge-base`，依次回退 `origin/main` → `HEAD`）；仅审未提交改动传 `--base HEAD`。
- **仅审已提交**：工作区含无关脏改动或做最终分支验收必传 `--committed-only`。
- **上下文与门禁**：`--spec <path>`（实施方案，如 `/tmp/orch-<id>/impl.md`，按需查阅禁全文内联；同目录若有 `common.md` 一并作为既有拍板参考）、`--check-cmd "<cmd>"`（如 `mvn -B -pl <modules> -am -DskipTests test-compile`）、`--dry-run`（仅跑 R1 双审与主控裁决不改代码）、`--include-tests`、`--out-dir <path>`（如 `/flow` 可指定落 `<orch_dir>/review-loop/`）。

## 标准闭环流程

确定性 Git 快照、过滤分层与漏修核对统一走极薄助手：
`HELPER=~/.agents/skills/review-loop/scripts/review_helper.py`

### R0. 初始化与工作区洁净检查

1. 运行 `python3 "$HELPER" init`（透传 `--base` / `--committed-only` / `--include-tests` / `--out-dir`），获得：
   - 状态目录 `out_dir`（默认 `/tmp/review-loop-<timestamp>-...`，存放 `ledger.md`、`contract-brief.md`、`r<N>-{agy,gpt}.md`、`r<N>-delta.diff`、`check-r<N>.log`）；
   - 无污染初始快照 `initial_tree`（报告附 `git diff <initial_tree>` 整体回溯）；
   - 自动过滤测试文件、`R100` 纯重命名与锁/二进制文件后的分片清单（`tier1_chunks`、`tier2_chunks`、`is_large_diff`、`file_map_file`）。
2. **洁净闸门**：若传了 `--committed-only` 且 `dirty_overlap_files` 非空（工作区未提交修改与待审文件重叠），**暂停并提示先 `git stash` / 提交**（无头模式下返回 `BLOCKED`）；若 `chunks` 为空直接收敛返回 `PASS`。
3. 在 `<out_dir>/ledger.md` 初始化账本（记录 `initial_tree`、基准、配置与空表）。

### R1 超大 Diff 三层漏斗（当 `is_large_diff == true`，即 `> 2500` 行或 `tier1_chunks > 3`）

避免把几千上万行改动硬塞给双审导致上下文污染、跨模块失明或主控爆仓：
1. **Tier 1 / Tier 2 风险分层（脚本已自动分桶）**：
   - **`tier1_chunks`（核心逻辑/事务/并发/MQ/SQL/配置/契约，单片已收紧至 `<= 900` 行 / `<= 10` 文件）**：全部走 `agy` ∥ `gpt` 全新双审精审；
   - **`tier2_chunks`（纯 DTO/VO/Entity/Enum/Converter 等样板）**：**不混入核心双审**；仅派 **1 次单模型轻审**快扫硬规范（如 `BaseEntity` 继承、字段类型/序列化/空安全），其余仅在审 Tier 1 核对字段时按需点查。
2. **先抽全局契约摘要（`<out_dir>/contract-brief.md`，≤ 80 行）**：
   - 主控读取 `file-map.md` + 关键接口/Schema 变更（或优先复用 `--spec` 核心契约章节），提炼 ≤ 80 行摘要：改动了哪些外部 API/RPC/MQ/DB 结构、核心状态流转、3~5 条关键不变量；
   - 将 `contract-brief.md` 路径随同本片局部 diff 传给每个 Tier 1 Reviewer，确保**单片零污染 + 跨模块零盲区**。
3. **分波次推进（防主控窗口撑爆）**：
   - 按依赖顺序分波次审（契约/数据/消费层 → 核心业务编排层），**每波次最多并发 2~3 个 Tier 1 分片**；每波次回收后立即去重核实写入 `ledger.md` 再开下一波次，绝不把几十份长报告堆积在主控对话中。

### 循环 Round `N` = `1 .. max_rounds`

#### Step 1：并行拉起全新只读双审（`agy` ∥ `gpt`）

- 默认模型：`/agy` 用 `gemini-4-neon-high`（`--mode plan`），`/gpt` 用 `gpt-6.3-astra` `medium`（`--sandbox read-only`；显式指定模型/档位时按 `/agy`、`/gpt` 规范透传）。
- 统一通过 `~/.agents/skills/agy/scripts/run_agy.sh` 与 `~/.agents/skills/gpt/scripts/run_gpt.sh` **并发后台拉起、等待自然退出（不轮询）**；每轮必须新会话（禁传 `--conversation` / `--resume`）。
- **覆盖门禁**：若任一 Tier 1 分片双模型均失败（0 覆盖），绝不宣布收敛，直接报 `BLOCKED`。
- **双审提示词约束**（精简落盘用 `--prompt-file` 传参）：
  - **R1 全量初审**：传入本片 diff 路径 + `file-map.md`（多片时）+ `contract-brief.md`（超大 diff 时）+ 可选 `--spec` 路径；要求只读查源码核实后输出结构化 Markdown：`[ID][P0|P1|P2][类别][概率][预估行数] 文件:行号 — 标题`、具体触发路径、最小修复建议；无实质问题回 `LGTM` **并附 3~5 行已核验的关键不变量与源码锚点**（禁无证据纯 `LGTM`，仍严禁凑 `P2`）。
  - **R2+ 增量复审**：**仅传 `r<N-1>-delta.diff` 路径 + `<out_dir>/ledger.md` 路径**；明令只查两件事——① 上轮 `FIXED` 是否修到位；② 修复是否引入新 `P0`/真实 `P1`。**严禁重提 `WONT_FIX`/`ASK_HUMAN`，严禁发散新 `P2`/风格建议**；无新阻塞直接回 `LGTM`。
- 回收后落盘 `<out_dir>/r<N>-agy.md`、`<out_dir>/r<N>-gpt.md`，不在主控回复中粘贴报告全文。

#### Step 2：当前主控独立核实与第一性原理裁决

去重合并双审意见（标出 `agy+gpt` 双审共识 vs 单审独报），结合当前会话上下文、`common.md` 既有拍板与源码点查逐条裁决并追加到 `<out_dir>/ledger.md`：

| 裁决 | 阻塞？ | 判定标准 |
|---|---|---|
| **`FIX`** | **是** | 核实为真的 `P0`（确定性 Bug、数据错乱/安全、仓库 `AGENTS.md` 硬规范违规）或高 ROI 真 `P1` |
| **`SIMPLIFY`** | **是** | 真实风险但主路径不应复杂化，可用 `<= 15` 行轻量方案（Fail-Fast/关键日志/唯一约束）治本 |
| **`WONT_FIX`** | 否 | 源码核实为误报；已有外围兜底（事务/MQ重试/幂等/补偿）；防御代价大于风险；纯风格/范围外重构（单审 `P2` 快速剪枝） |
| **`ASK_HUMAN`** | 视情况 | 确涉核心资损、架构级大改（`> 30` 行）或契约/语义冲突；**交互模式阻塞级当场暂停问用户，无头模式立即 `FUSE` 退出交外层** |

- **收敛判定**：本轮阻塞项（`FIX + SIMPLIFY`）为 `0`（或 `--dry-run` 完成 R1 裁决）→ **立即跳出循环，返回 `PASS`**。
- **熔断保护**：同一文件连续 `2` 轮因修复引入新阻塞项，或修复改动明显膨胀 → **立即暂停并保留 `<out_dir>`，返回 `FUSE`**。

#### Step 3：定向治本修复 + 校验 + 漏修门禁

1. 记录修复前快照：`pre_fix_tree=$(python3 "$HELPER" snapshot)`。
2. **分层修复**：
   - **轻量修复**（`<= 3` 文件且根因清晰）：当前主控直接最小化治本修复（守仓库 `AGENTS.md`，禁塞脏兼容分支、禁触碰 `WONT_FIX`/`ASK_HUMAN`）。
   - **较重修复**（跨多文件/改动集中）：委派 `/agy --mode accept-edits` 定向施工（传批准清单、`DO_NOT_TOUCH` 及 `--hook-files` 白名单）；仅 `--check-cmd` 失败重试时允许 Fixer 用 `--conversation` 热续接（最多 2 次），下一轮 Reviewer 仍强制全新会话。
3. **编译/门禁校验**：如提供 `--check-cmd`（或改动 Java 生产代码需跑最小模块 `test-compile` / `dev-hooks`），执行并将日志落盘 `<out_dir>/check-r<N>.log`。重试仍失败 → 保留 `<out_dir>`、输出 `pre_fix_tree` 回滚提示并终止（`FUSE` / `BLOCKED`）。
4. **精确增量与漏修门禁**：
   ```bash
   python3 "$HELPER" delta --pre "$pre_fix_tree" \
     --expected-files "<逗号分隔的批准文件路径>" \
     --out "<out_dir>/r<N>-delta.diff"
   ```
   - `untouched_expected_files` 非空 → **禁止静默记为 `FIXED`**，当场补修或说明根因改点后更新账本。
   - `has_any_change == false` → 停止循环并如实报告；`has_any_change == true` 但 `has_delta == false`（如仅修改了默认跳过的测试文件）→ 不向 Reviewer 发送空 delta，确认 `--check-cmd` 通过后直接更新账本并收敛。
   - 更新 `<out_dir>/ledger.md`，携 `r<N>-delta.diff` 进入 Round `N+1`。

## 与 `/flow` 集成契约（无头运行兼容）

当被 `/flow deliver` 的收尾交付（Delivery Tail）拉起时，自动遵循以下边界契约（单窗口互动跑时完全不变）：
- **无头零挂起**：严禁停等交互确认；遇阻塞级 `ASK_HUMAN`（契约/范围冲突）或连续 2 轮同文件不收敛直接写明现场与 `<out_dir>/ledger.md` 后以 **`FUSE`** 退出；遇工具故障/脏文件重叠/分片 0 覆盖以 **`BLOCKED`** 退出。
- **标准结论回传**：最终报告顶部明确输出 `result: PASS | FUSE | BLOCKED`、`code_changed: true | false`、`initial_tree`、`rounds_run` 与 `<out_dir>` 路径，方便 `/flow` 决定是否重跑构测并 commit/push 刷新 `feature_sha`（或按 4 类停机条件写 Base `blocker`）。

## 最终交付汇报

输出精炼中文报告：
1. **收敛状态**：`result`、`code_changed`、执行轮次与终止原因、`initial_tree`（附 `git diff <initial_tree>` 整体对比命令）；
2. **✅ 已修复阻塞项**：按轮次列 `文件:行号`、来源与治本改法；
3. **⏭️ 已拦截非阻塞 / 过度防御项**：精炼列出拒绝理由；
4. **❓ `ASK_HUMAN` 待拍板项 & ⚠️ 告警**（如有）。
5. 正常收敛且无外层审计保留要求时清理 `<out_dir>`；异常/熔断/有未决项时保留 `<out_dir>` 并打印路径。
