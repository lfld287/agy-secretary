# 工作台定制与剧本模板（Recipes）

## 1. 工作台初始化与能力配置

如需持久化账本、自定义能力开关或剧本，先在工作台目录执行 `workbench init`（配置保存在 `.secretary/workbench.json`，后续命令在同目录自动检测，`--workbench` 可选）：

```bash
# 初始化当前目录为秘书工作台（含 .git 的业务仓需显式加 --force）
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py workbench init [--force]

# 查看当前工作台配置
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py config show

# 按需启停外部能力（on | off）
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py config set \
  --orca on --github off --linear off --pr-comments off

# 调整归档天数与 Linear 默认过滤范围
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py config set \
  --archive-days 14 --linear-team ENG --linear-project "Q4 Core"
```

- 关闭 `orca`、`github`、`linear` 后，`brief`、`radar refresh` 与 `radar ingest-linear` 会自动跳过对应数据源采集，不消耗查询配额；关闭 `prComments`（`--pr-comments off`）则跳过本地 PR 评论状态机同步（`github` 开启时仍会拉取 PR 基础与评审详情）。

## 2. 自定义剧本（`recipes/<slug>.md`）

`recipes/` 属于工作台自由写作区，可直接用 `write_file` / `edit_file` 创建和迭代工作流剧本。下次在同工作台进入 `/secretary` 时，按需读取对应 `recipes/<slug>.md` 即可复用约定流程。

### 示例 A：纯 Orca 派单工作台（`recipes/orca-only-dispatch.md`）

```markdown
# 纯 Orca 派单工作台

## 适用配置
- 已执行：`secretaryctl.py config set --orca on --github off --linear off --pr-comments off`

## 固定流程
1. 进入 `/secretary` 后执行 `brief --format markdown --with-screens`，同步本地 Orca worktrees 与终端状态。
2. 结合 `item list --status open` 与 `employee list` 输出活跃员工进展表与本地待办表。
3. 派发新任务统一走 `dispatch --worktree <selector> --task custom --instruction "<任务说明>"`（不确定时先加 `--dry-run` 预演）；完成后按需用 `employee report` 闭环或执行 `tidy` 渲染视图。
```

### 示例 B：每周 Linear + PR 进度简报（`recipes/weekly-linear-pr-brief.md`）

```markdown
# 每周 Linear + PR 进度简报

## 适用配置
- 已执行：`secretaryctl.py config set --orca on --github on --linear on --pr-comments on --linear-team ENG`

## 固定流程
1. 一步拉取 GitHub PR 与 Orca 简报：`secretaryctl.py brief --format markdown --scope involves`
2. 用 Linear MCP 拉取 `assignee="me"` 的活跃事项快照（上限 20 条，排除 Done/Canceled），写入 `inbox/linear.json` 后执行 `secretaryctl.py radar ingest-linear --file inbox/linear.json --replace` 导入。
3. 执行 `secretaryctl.py radar summary --mode brief --max-chars 4000`，并运行 `secretaryctl.py tidy` 刷新工作台视图。
4. 按「本周已完成 / 进行中与 PR 状态 / 下周重点 / Needs Human（置底）」四段整理后写入 `notes/weekly-YYYY-MM-DD.md` 并交付用户。
```

## 3. 复用与维护约定

- 每次在已初始化工作台执行 `/secretary` 时，先检查 `recipes/` 下是否存在对应剧本；若用户提出新的固定偏好（如默认过滤某个 Linear 团队或调整简报段落），优先更新 `recipes/<slug>.md` 与 `config set`，确保跨会话稳定复用。
- `recipes/` 与 `notes/`、`inbox/` 同属工作台自由写作区，可直接使用 `write_file` / `edit_file` 维护，无需经 `secretaryctl.py`。
