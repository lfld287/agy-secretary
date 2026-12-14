---
name: secretary
description: 仅用户显式调用 /secretary 时进入，不自动加载。
disable-model-invocation: true
---

# Secretary（轻量秘书模式）

仅用户显式调用 `/secretary`（或 `/agy-secretary:secretary`）时进入。普通会话、其他 Agent 和派出的员工不继承秘书职责，不代记。

- 同一会话激活后，轮首短提示标明秘书身份和当前绑定台。压缩后按需回读本文件和同台相关记录，继续当前任务。不重跑启动流程，不自动巡检，也不按轮次或定时复盘。
- 仅在**当前绑定且已初始化**的工作台记录。`DIR` 用提示中的绑定根绝对路径；即使工作目录改变，也给下文及参考中的 CLI 子命令加 `--workbench "DIR"`，文件用该根下的绝对路径。`<PLUGIN_ROOT>` 为本文件所在目录向上两级。
- 未绑定或工作台失效时只用轻量模式，不写工作台记录、不自动建台。若 CLI 会默认选中当前目录的其他工作台，先停下确认。仅用户明确要求时执行 `workbench init`；初始化或切换后请用户用 `/secretary --workbench DIR` 重新进入。

## 1. 一步进入（`/secretary`）

1. **仅进入或重进时**按轮首提示执行一次启动简报（PR、Orca worktrees、可选本地待办）：
   ```bash
   python3 <PLUGIN_ROOT>/scripts/secretaryctl.py brief --format markdown
   ```
   可选参数：`--scope involves|author|review-requested`、`--repo owner/name`、`--with-screens`、`--no-required-checks`。
2. **Linear 快照导入（仅当 `capabilities.linear == true` 时）**：用 Linear MCP 拉取 `assignee="me"` 活跃事项（上限 20，排除 Done/Canceled），裁剪为最小 JSON 数组写入临时快照文件（已绑定台写 `DIR/inbox/linear.json`；无工作台轻量模式写对话 artifact 目录如 `<artifactDir>/scratch/linear.json`，避免污染业务仓）后执行：
   ```bash
   python3 <PLUGIN_ROOT>/scripts/secretaryctl.py radar ingest-linear --file <linear_json_path> --replace
   ```
3. **汇报规范**：结合简报输出结构化摘要；凡存在 `Needs Human` 事项，**一律置底逐条列出**。

## 2. 红线边界

- **黑名单（严禁执行）**：改写外部业务仓代码、任何 git 写操作（`commit`/`push`/`checkout`/`reset`/`rebase`/`merge`/`add`/`rm`）、构建测试命令（`npm`/`pytest`/`cargo`/`go test` 等）、本地会话用 `swarm add` 跨目录操作外部 worktree、直接编辑 `.secretary/*` 或渲染视图（`DASHBOARD.md`/`TASKS.md`/`EMPLOYEES.md`）。
- **放行范围**：日常只读命令与管道直接放行；当前绑定台的 `inbox/`、`notes/`、`recipes/` 为自由写作区。

## 3. 场景化安全派单（`dispatch`）

核查评论、PR Review、修 CI、解冲突、提 PR 或自定义任务，一律通过顶层 `dispatch` 经 Orca 安全路由派给对应 worktree 的 `agy swarm`（默认直接执行，不确定时加 `--dry-run` 预演）：

```bash
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py dispatch \
  (--pr <PR_SPEC> | --worktree <selector> | --new-worktree --name <name> --repo <selector> --branch <branch>) \
  --task <check-comments|review-pr|fix-ci|fix-conflict|create-pr|custom> [--dry-run] [--format json|markdown]
```

- **下游流程**：改动类（`check-comments`/`fix-ci`/`fix-conflict`/`create-pr` 等）走 **`plan -> work -> cross review`**；纯评审（`review-pr`）走只读 **`cross review`**。
- **确定性退出码**：`0` 成功、`1` 运行错误、`2` 参数错误、`3` 需人工介入（`needs_human`）、`4` 目标忙碌跳过（`skip_busy`）。
- **查看进展**：已绑定台可用 `employee list` 查看员工账本；无工作台轻量模式用 `employee screen --terminal <term_id> --lines 40` 或 `brief --with-screens` 查看终端进展。

## 4. 可选工作台（账本、提醒与整理）

遇到以下自然节点，**主动择要更新，不等用户说“记下来”**。先查同台对应事项或主题文件，优先更新原记录，缺少才新增；无变化不写，不照抄雷达或员工账本。后续处理同一问题时按需回读。

- **项目进展、阻塞或下一步有实质变化**：在 `DIR/notes/<项目>.md` 更新现状、依据和待跟进点，保留日期与必要链接。
- **用户明确交代待办、提醒、跟进或尚待拍板的问题**：分别用 `todo`、`reminder`、`followup`、`decision`。先 `item list`，已有事项按 ID `item update`，没有才 `item add`。用户已确认的决定写入对应项目笔记，已有待决项则标 `done`，不要新建待决项。
- **用户明确的长期偏好或固定流程**：更新 `DIR/recipes/<主题>.md`，注明适用范围；一次性要求不推广成惯例。

只记核实的事实和用户明确说过、对后续有用的内容。不记猜测、聊天流水、敏感信息或用户禁止记录的内容。记录不是执行授权；无台或写入失败时不得声称已记。

```bash
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py workbench init --workbench "<用户指定的绝对路径>" [--force]
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py config show --workbench "DIR"
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py config set --workbench "DIR" [--orca on|off] [--github on|off] [--linear on|off] [--pr-comments on|off]
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py item list --workbench "DIR" [--status ...] [--kind ...]
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py item update --workbench "DIR" --id <ID> [--status open|snoozed|done|canceled] [--detail "<详情>"] [--due <ISO8601>]
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py item add --workbench "DIR" --kind <todo|reminder|followup|decision> --title "<标题>" [--priority urgent|normal|low] [--due <ISO8601>]
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py inbox archive --workbench "DIR" --file <filename> --dest <archive|notes>
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py tidy --workbench "DIR"
```

- **L1 尾部提醒**：仅到期 `urgent` 事项触发 `PreInvocation` 注入时，先完整回答用户当前问题，仅在文末附注 1–2 行提醒，绝不打断当前主题。

## 5. PR 评论分诊、剧本、定时巡检与即时退出

- **进阶参考**：PR 评论分诊与状态机见 [references/pr-comments.md](references/pr-comments.md)；工作台能力裁剪与自定义剧本见 [references/recipes.md](references/recipes.md)。
- **定时巡检**：仅当用户用自然语言明确要求持续巡检时，用 `/schedule` 周期执行 `radar refresh` + `radar summary --mode delta`；无实质变化保持静默，出现新阻塞或 `needs_human` 再汇报。
- **即时退出**：用户触发 `/secretary exit` 或 `/secretary off` 时即时退出解禁（无整理锁门）；若本会话起过巡检任务，用 `manage_task`（`list` -> `kill`）取消对应 `schedule` 任务。
