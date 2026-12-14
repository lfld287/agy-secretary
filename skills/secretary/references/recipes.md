# 工作台定制与剧本模板（Recipes）

## 1. 工作台初始化与能力配置

仅应用户明确要求初始化指定目录，随后请用户用 `/secretary --workbench DIR` 重新进入。以下配置和剧本仅用于当前绑定且已初始化的工作台。`DIR` 代入绑定根绝对路径，剧本中简写的命令也要带 `--workbench "DIR"`，文件路径相对此根展开为绝对路径。

```bash
# 初始化用户指定的目录（含 .git 的业务仓需显式加 --force）
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py workbench init --workbench "<用户指定的绝对路径>" [--force]

# 查看当前工作台配置
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py config show --workbench "DIR"

# 按需启停能力（on | off）
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py config set --workbench "DIR" \
  --rex on --mailbox on --github off --linear off --pr-comments off

# 调整归档天数与 Linear 默认过滤范围
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py config set --workbench "DIR" \
  --archive-days 14 --linear-team ENG --linear-project "Q4 Core"
```

- 关闭 `rex`、`mailbox`、`github`、`linear` 后，`brief`、`radar refresh` 与 `radar ingest-linear` 会自动跳过对应数据源或信箱采集，不消耗查询配额；关闭 `prComments`（`--pr-comments off`）则跳过本地 PR 评论状态机同步（`github` 开启时仍会拉取 PR 基础与评审详情）。

## 2. 自定义剧本（`recipes/<slug>.md`）

`recipes/` 属于工作台自由写作区，可直接用 `write_file` / `edit_file` 创建和迭代工作流剧本。下次在同工作台进入 `/secretary` 时，按需读取对应 `recipes/<slug>.md` 即可复用约定流程。

### 示例 A：纯 Rex + 双向信箱派单工作台（`recipes/rex-only-dispatch.md`）

```markdown
# 纯 Rex + 双向信箱派单工作台

## 适用配置
- 已执行：`secretaryctl.py config set --rex on --mailbox on --github off --linear off --pr-comments off`

## 固定流程
1. 进入 `/secretary` 后执行 `brief --format markdown --with-screens`，同步本地 Git worktrees、Rex 终端块与信箱摘要；若有待领来信，立即执行 `mail claim` 读取正文。
2. 结合 `worktree list`、`item list --status open` 与 `employee list` 输出活跃员工进展表与本地待办表；需要显式绑定 PR 时用 `worktree link --worktree <selector> --pr <PR_SPEC>`。
3. 派发新任务统一走 `dispatch --worktree <selector> --task custom --instruction "<任务说明>"`（只读调查加 `--read-only`，不确定时先加 `--dry-run` 预演，忙碌时可加 `--queue`）。
4. 等待 `antigravity` 员工回报时，用 `run_command(WaitMsBeforeAsync=500, IsDaemon=false)` 挂起 `mail watch`，唤醒后执行 `mail claim`；需追问或追加授权时用 `mail send --to <E-xxx|addr> --text "..." [--edit] [--commit] [--push]`。
5. `codex`/`claude` 员工通过 `employee screen --block <BLOCK>` 查看输出并用 `employee report` 闭环；不再复用某员工时执行 `employee retire --target <E-xxx|addr>`，最后按需 `tidy` 渲染视图。
```

### 示例 B：每周 Linear + PR 进度简报（`recipes/weekly-linear-pr-brief.md`）

```markdown
# 每周 Linear + PR 进度简报

## 适用配置
- 已执行：`secretaryctl.py config set --rex on --mailbox on --github on --linear on --pr-comments on --linear-team ENG`

## 固定流程
1. 一步拉取 GitHub PR、Git worktrees 与 Rex 简报：`secretaryctl.py brief --format markdown --scope involves`（有未领来信先 `mail claim`）。
2. 用 Linear MCP 拉取 `assignee="me"` 的活跃事项快照（上限 20 条，排除 Done/Canceled），写入 `inbox/linear.json` 后执行 `secretaryctl.py radar ingest-linear --file inbox/linear.json --replace` 导入。
3. 执行 `secretaryctl.py radar summary --mode brief --max-chars 4000`，并运行 `secretaryctl.py tidy` 刷新工作台视图。
4. 按「本周已完成 / 进行中与 PR 状态 / 下周重点 / Needs Human（置底）」四段整理后写入 `notes/weekly-YYYY-MM-DD.md` 并交付用户。
```

## 3. 复用与维护约定

- 按需回读同台对应剧本。用户明确长期偏好（如默认筛选某个 Linear 团队或调整简报段落）时，先查后更新同主题剧本，无变化不写。记录偏好不等于授权改配置或启动巡检。
- `recipes/` 与 `notes/`、`inbox/` 同属工作台自由写作区，可直接使用 `write_file` / `edit_file` 维护，无需经 `secretaryctl.py`。
