# `/secretary tidy` 盘点整理、一次性换班与工作树清理规程

本文件仅在活跃秘书会话收到 `/secretary tidy`（或 `/agy-secretary:secretary tidy`）时按需读取，用于盘点在途员工、回收已完工会话、对高上下文员工执行一次性交接换班，以及盘点可清理的已合入 worktree。

## 1. 前置收信与现状盘点

1. **先收未领信**：若 Hook 提示待领员工回信数 `> 0`，先运行 `ctl mail claim` 领取并核对全部未领回信。
2. **盘点账本**：运行 `ctl view` 查看全部 `registered` 员工的 `id`、`path`、`blockId`、`sessionId`、`sourceRepo`、`ref`、`sha`、未领信数与近期状态；按需对单个员工运行 `ctl mail inbox --with <ID>` 复核历史回信。
3. **0 名在途员工短路**：若当前无 `registered` 员工，跳过第 2–4 节，直接进入第 5 节盘点 `<desk>/worktrees/` 下的已合入 worktree。

## 2. 秘书综合裁决（判断权归秘书）

每名 `registered` 员工统一由秘书综合账本、历史回信与信箱回复拍板归入三类之一，不由员工自判：

- **`idle`（已完工空闲）**：任务已完结、无待跟进且未领信为 0 -> 无风险时可直接进入第 3 节退场关块。
- **`handoff`（工作中且上下文 `>= 70%`，待用户逐个确认 reset）**：仍在推进且上下文占用率 `>= 70%` -> **禁止未经用户同意直接触发停写/交接/回收重建**，须先列入第 6 节汇总清单逐个询问用户是否 reset，仅对用户明确同意的员工执行第 4 节换班。
- **`keep`（保留继续，`< 70%`）**：仍在推进且上下文占用率 `< 70%` -> 保持运行不动。

收集事实的顺序：

1. **明确完工直接判 `idle`**：若账本与历史回信已明确表明该员工任务完工、无待跟进且未领信为 0，直接判 `idle`，免发额外问询。
2. **信箱问询与回收回复**：对状态或上下文占用率不明的员工，统一通过 `ctl mail send --to <ID>` 问询其当前进展、是否有 `working` 状态的 Swarm 成员及上下文占用率（%）；**严禁使用 `rex block capture` 抓屏或 `rex send`**。随后用 `run_command(WaitMsBeforeAsync=500, IsDaemon=false)` 挂起一次性后台 `ctl mail watch --timeout <remaining>`（默认总预算 180 秒；若返回 `already_watching`，直接复用已挂起的后台监听按剩余预算收齐回复），唤醒后 `ctl mail claim` 汇总。
3. **保守兜底**：超时未回、失联、状态不明或无法确认已停写的员工，一律**保守保留**，不自动 `retire` 或关块，在最终汇报中如实告知用户。

## 3. `idle` 员工退场关块

对判为 `idle` 的员工执行：

```bash
ctl employee retire --id <OLD_ID> --close-block
```

- 核对返回的 `returned` 字段：若退回了非本次 `tidy` 问询的业务未领信，须向用户告警或记录跟进，不得悄悄丢弃。
- 核对返回的 `blockClose` 字段：若 `blockClose.closed != true`，按 `reason`（如 `missing_block_id`、`timeout`、`failed` 等）排查；后续可对已退场员工重试 `ctl employee close-block --id <OLD_ID>`，切勿因此强删工作树。

## 4. `handoff` 员工一次性交接换班（`>= 70%`，须先逐个获用户确认）

**确认门禁（硬规则）**：对仍在工作且上下文占用率 `>= 70%` 的员工，**严禁未经用户明确同意直接发信停写、写交接、退场或重建**。秘书须先在第 6 节盘点汇总中逐个列出候选员工（ID、工作区路径、当前进展、上下文占用率及账本/回信依据），逐一询问用户是否要 reset；**仅对用户明确同意的员工**，才按 4.1–4.3 执行一次性交接换班。

换班采用工作台 `archive/` 下的一次性 Markdown 文件，不放 `worktrees/`（避免污染 `git status`），也不放 `.secretary/`（严禁员工触碰）。

### 4.1 核实 `blockId`、生成精确路径并指令旧员工停写

发起换班停写前，先通过 `ctl view` 核实旧员工记录是否包含 `blockId`：若缺失 `blockId`（历史遗留或手动登记员工），须提前向用户说明退场后无 Rex 块可自动关闭，后续需确认旧进程已退出再接班。

由秘书生成精确绝对路径（`<old_id[:12]>` 为旧员工 ID 前 12 位，时间戳为 UTC）：

```text
<desk>/archive/handoff-<old_id[:12]>-<YYYYMMDDTHHMMSSZ>.md
```

通过 `ctl mail send --to <OLD_ID>` 下发换班指令，明确要求旧员工：

1. 立即停止新派工，通知所有 `working` Swarm 成员停写并等待其进入 `waiting` 或 `killed`；
2. 以独占、防符号链接、权限 `0600` 的方式（如 `python3` 使用 `os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)`，严禁覆盖既有文件或跟随符号链接）将简明交接写入上述精确绝对路径（严禁列目录 `archive/` 或触碰其他工作台文件）；若受限环境写入失败，改为直接将交接正文通过 `ctl mail send --text-file -` 回传，由秘书代写入该路径；
3. 回信确认「已全部停写」并附回交接路径（或回退正文），随后重挂 `mail watch` 且不再改码或派工，等待 `endpoint_retired`。

建议的轻量 6 项交接清单（无严格 Schema，**严禁写入密钥、令牌或凭据**）：

1. **目标与验收**：本次任务目标与明确验收标准。
2. **Git 现场与未提交改动**：当前分支 / HEAD SHA、已修改与未跟踪文件概览。
3. **已完成与证据**：已完成的步骤、提交 SHA、实测命令与退出码/关键结果。
4. **进行中与中断点**：尚未收尾的工作与精确中断位置。
5. **下一步**：接班员工应立即衔接的具体动作。
6. **关键文件与约束**：核心文件路径、范围边界及远端写操作授权状态。

### 4.2 回收前校验

收到旧员工回信后，按顺序核查：

1. 旧员工已明确确认所有 Swarm 成员全部停写；
2. 若由旧员工直写，核对回信路径与秘书指定路径完全一致，且该路径为**常规文件、非符号链接、非空**；
3. 若走受限回退路径，由秘书以独占、防符号链接、`0600` 方式（`O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW`）将回信交接正文写入指定 `<desk>/archive/handoff-*.md` 路径并确认非空。

任一校验未通过时，保守保留旧员工，不执行退场或换班。

### 4.3 先退场关块，再原路径拉起新员工

`tidy` 换班统一采用路径 A（先退场关块防双写并保留 `returned` 未领业务信件；**严禁先 `retire` 再传 `--replace`，也不在 `tidy` 中使用 `--replace` 路径 B**）：

1. 执行 `ctl employee retire --id <OLD_ID> --close-block`，**立即保存并核对返回的 `returned` 列表**（无论 `blockClose.closed` 是 `true` 还是 `false`，绝不在关块失败恢复分支里跳过 `returned` 核对）：若含非本次 `tidy` 问询的业务未领信，先记录留存，待一并带入接班首信或向用户告警，不得悄悄丢弃；
2. 核对返回的 `blockClose` 字段，确认 `blockClose.closed == true`：
   - 若 `blockClose.closed != true` 且存在 `blockId`，先排查原因并重试 `ctl employee close-block --id <OLD_ID>`；
   - 若仍为 `closed == false`（含 `missing_block_id`、块已提前关闭或关块超时），可通过 `rex block call -b "$block" process`（有 `blockId` 时）或请用户确认旧进程已退出，并核实原 worktree 目录仍在且无活跃写手后，再继续第 3 步拉起接班员工（避免永久卡死）；
3. 在原 worktree 路径启动新员工（**不传 `--replace`**，继承原 `sourceRepo`/`ref`/`sha` 及按需 `--rex-session` / `--auto`），并在首信中给出上述一次性交接文件的精确绝对路径（以及第 1 步需承接的业务 `returned` 信件，如有）与接手要求：
   ```bash
   ctl employee launch --path "<原路径>" \
     [--source-repo "<sourceRepo>"] [--ref "<ref>"] [--sha "<sha>"] \
     [--rex-session "<sid>"] [--auto] \
     --text "接班继续原任务。请仅读取一次性交接文件 <desk>/archive/handoff-...md，读完后即按交接上下文进入 /swarm 协调推进，并在确认接手时 mail send 回复。"
   ```
   若接班员工因环境权限受限无法读取该交接文件，由员工回信告知，秘书核实精确交接路径后直接通过 `ctl mail send --to <NEW_ID> --text-file -` 转交正文；
4. **清理一次性文件**：待新员工确认接手（或已读完交接投入工作）后，由秘书**仅删除已校验过的精确路径**（严禁通配符批量删除）；若新员工启动失败，保留该文件供重试。

## 5. 已合入 Worktree 盘点与用户确认清理

无论本次是否有在途员工，均须通过现有 `ctl view` 与普通只读 `git` / `gh` 命令盘点 `<desk>/worktrees/`（零删除）：

1. **核对在途占用并只读盘点候选 worktree**：
   - 运行 `ctl view` 核对所有 `registered` 员工的 `path`（含员工位于某 worktree 子目录时的父 worktree），凡仍在途占用的 worktree 一律标为活跃、不列入清理。
   - 对 `<desk>/worktrees/` 下非在途的 git worktree 目录，逐个运行只读 `git` 命令（一律设置 `GIT_OPTIONAL_LOCKS=0`）：
     ```bash
     GIT_OPTIONAL_LOCKS=0 git -C "$wt" status --porcelain -uall --ignored=matching
     GIT_OPTIONAL_LOCKS=0 git -C "$wt" symbolic-ref -q HEAD   # 非零表示分离头
     GIT_OPTIONAL_LOCKS=0 git -C "$wt" rev-parse HEAD
     GIT_OPTIONAL_LOCKS=0 git -C "$wt" merge-base --is-ancestor HEAD <主干引用>
     ```
     按需辅以只读 `gh pr view` 核实远端 PR 合并状态（对照精确提交与合并结果），并用 `GIT_OPTIONAL_LOCKS=0 git -C "$wt" rev-parse --git-common-dir` 确认源仓位置。
   - **筛选标准（保守优先）**：仅将「无在途员工占用 + 工作区完全干净（`status --porcelain -uall --ignored=matching` 输出为空）+ 已合入主干引用或有明确已合入 PR 证据」的 worktree 列为推荐清理候选。以下情况均**不推荐清理**（按需如实告知用户）：
     - 脏工作区、存在未提交改动、未跟踪文件、被忽略文件（如 `.env`）或子模块改动；
     - 仍有在途员工占用（含子目录占用）；
     - 未合入或无保留证据的分离头（detached `HEAD`）。
2. **必须逐个列出并逐项询问用户确认**：将每一个候选 worktree **逐条列出**（路径、分支/`HEAD`、是否干净、原员工状态、合入依据），让用户对**每个 worktree 分别确认**是否清理，**绝不默认打包全删，绝不擅自删除任何 worktree**。
3. **获准后执行前复核与安全清理**：仅对用户逐项明确确认的 worktree，在执行每一条 `git worktree remove` 前，**必须重新复核**：
   - 运行 `ctl view` 确认仍无在途员工占用（含子目录）；
   - 重新核对当前 `branch`、`HEAD` 与干净状态（`GIT_OPTIONAL_LOCKS=0 git -C "$wt" status --porcelain -uall --ignored=matching` 为空）仍与用户确认时完全一致；
   - 任一项发生漂移即立即中止该条移除并向用户报告。
   复核无漂移后再执行（**绝不默认加 `--force`**）：
   ```bash
   # 普通源仓
   git -C "$repoRoot" worktree remove "$path"
   # 裸仓（无工作区主仓时）
   git --git-dir "$commonDir" worktree remove "$path"
   ```
   若存在嵌套父目录已清空且严格位于 `<desk>/worktrees/` 内，可按需 `rmdir` 移除空父目录。

## 6. 盘点汇总、逐项确认与收尾

1. 若当前仍有 `registered` 员工，立即用 `run_command(WaitMsBeforeAsync=500, IsDaemon=false)` 重挂一次性后台 `ctl mail watch`。
2. 盘点完成后，向用户一次性清晰列出三类清单（无则注明无）：
   - **已关掉的空闲员工**：已执行 `retire --close-block` 的 `idle` 员工、关块结果与任何退回信件提示（及保持运行的 `keep` / 保守保留员工简况）；
   - **待你逐个确认是否 reset 的工作中员工（`>= 70%`）**：逐条列出员工 ID、工作区路径、当前进展、上下文占用率及依据，请用户逐个确认是否执行换班；
   - **待你逐个确认是否清理的已合入 worktree**：逐条列出候选 worktree 的路径、分支/`HEAD`、是否干净、原员工状态与合入依据，请用户对每个 worktree 分别确认是否清理。
3. 仅在用户明确回复确认后，再对获批的员工执行第 4 节一次性交接换班，对逐项获批的 worktree 执行第 5 节 `git worktree remove`（并在仍有 `registered` 员工时重挂 `ctl mail watch`）。
