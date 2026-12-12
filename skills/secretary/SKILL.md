---
name: secretary
description: 触发即进入轻量秘书模式：一步拉取外部雷达简报（PR / Orca / 可选 Linear）、通过 Orca 安全派发工作区员工（dispatch），并按需启用可选本地工作台账本与整理。平时零上下文，仅 `/secretary` 手动触发。
disable-model-invocation: true
---

# Secretary（轻量秘书模式）

`<PLUGIN_ROOT>` 为本 `SKILL.md` 所在路径向上两级目录。以下命令中 `--workbench` **全部可选**（自动检测当前目录 `.secretary/workbench.json`，未初始化时轻量零污染运行）：

```bash
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py <command> [args...]
```

## 1. 一步进入（`/secretary`）

1. **一条命令拉取简报**（PR、Orca worktrees、可选本地待办）：
   ```bash
   python3 <PLUGIN_ROOT>/scripts/secretaryctl.py brief --format markdown
   ```
   可选参数：`--scope involves|author|review-requested`、`--repo owner/name`、`--with-screens`、`--no-required-checks`。
2. **Linear 快照导入（仅当 `capabilities.linear == true` 时）**：用 Linear MCP 拉取 `assignee="me"` 活跃事项（上限 20，排除 Done/Canceled），裁剪为最小 JSON 数组写入临时快照文件（已初始化工作台写 `inbox/linear.json`；无工作台轻量模式写对话 artifact 目录如 `<artifactDir>/scratch/linear.json`，避免污染业务仓）后执行：
   ```bash
   python3 <PLUGIN_ROOT>/scripts/secretaryctl.py radar ingest-linear --file <linear_json_path> --replace
   ```
3. **汇报规范**：结合简报输出结构化摘要；凡存在 `Needs Human` 事项，**一律置底逐条列出**。

## 2. 红线边界

- **黑名单（严禁执行）**：改写外部业务仓代码、任何 git 写操作（`commit`/`push`/`checkout`/`reset`/`rebase`/`merge`/`add`/`rm`）、构建测试命令（`npm`/`pytest`/`cargo`/`go test` 等）、本地会话用 `swarm add` 跨目录操作外部 worktree、直接编辑 `.secretary/*` 或渲染视图（`DASHBOARD.md`/`TASKS.md`/`EMPLOYEES.md`）。
- **放行范围**：日常只读命令与管道直接放行；已初始化工作台的 `inbox/`、`notes/`、`recipes/` 为自由写作区。

## 3. 场景化安全派单（`dispatch`）

核查评论、PR Review、修 CI、解冲突、提 PR 或自定义任务，一律通过顶层 `dispatch` 经 Orca 安全路由派给对应 worktree 的 `agy swarm`（默认直接执行，不确定时加 `--dry-run` 预演）：

```bash
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py dispatch \
  (--pr <PR_SPEC> | --worktree <selector> | --new-worktree --name <name> --repo <selector> --branch <branch>) \
  --task <check-comments|review-pr|fix-ci|fix-conflict|create-pr|custom> [--dry-run] [--format json|markdown]
```

- **下游流程**：改动类（`check-comments`/`fix-ci`/`fix-conflict`/`create-pr` 等）走 **`plan -> work -> cross review`**；纯评审（`review-pr`）走只读 **`cross review`**。
- **确定性退出码**：`0` 成功、`1` 运行错误、`2` 参数错误、`3` 需人工介入（`needs_human`）、`4` 目标忙碌跳过（`skip_busy`）。
- **查看进展**：已初始化工作台可用 `employee list` 查看员工账本；无工作台轻量模式用 `employee screen --terminal <term_id> --lines 40` 或 `brief --with-screens` 查看终端进展。

## 4. 可选工作台（账本、提醒与整理）

需持久化待办、笔记或能力开关时，显式初始化工作台：

```bash
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py workbench init [--workbench DIR] [--force]
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py config show | set [--orca on|off] [--github on|off] [--linear on|off] [--pr-comments on|off]
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py item add --kind <todo|reminder|followup|decision> --title "<标题>" [--priority urgent|normal|low] [--due <ISO8601>]
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py item update --id <ID> [--status open|snoozed|done|canceled]
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py item list [--status ...] [--kind ...]
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py inbox archive --file <filename> --dest <archive|notes>
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py tidy
```

- **L1 尾部提醒**：仅到期 `urgent` 事项触发 `PreInvocation` 注入时，先完整回答用户当前问题，仅在文末附注 1–2 行提醒，绝不打断当前主题。

## 5. PR 评论分诊、剧本、定时巡检与即时退出

- **进阶参考**：PR 评论分诊与状态机见 [references/pr-comments.md](references/pr-comments.md)；工作台能力裁剪与自定义剧本见 [references/recipes.md](references/recipes.md)。
- **定时巡检**：仅当用户用自然语言明确要求持续巡检时，用 `/schedule` 周期执行 `radar refresh` + `radar summary --mode delta`；无实质变化保持静默，出现新阻塞或 `needs_human` 再汇报。
- **即时退出**：用户触发 `/secretary exit` 或 `/secretary off` 时即时退出解禁（无整理锁门）；若本会话起过巡检任务，用 `manage_task`（`list` -> `kill`）取消对应 `schedule` 任务。
