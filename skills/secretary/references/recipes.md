# 工作台定制与剧本模板（Recipes）

## 1. 工作台级能力启停与参数配置

每个秘书工作台通过 `.secretary/workbench.json` 独立保存能力开关与过滤条件，修改后仅影响当前工作台，下次在同目录打开自动沿用。

```bash
# 查看当前工作台配置
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py config show --workbench .

# 按需启停外部能力（on | off）
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py config set --workbench . \
  --orca on --github off --linear off --pr-comments off

# 调整归档天数与 Linear 默认过滤范围
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py config set --workbench . \
  --archive-days 14 --linear-team ENG --linear-project "Q4 Core"
```

- 关闭 `orca`、`github`、`linear` 后，`radar refresh` 与 `radar ingest-linear` 会自动跳过对应数据源采集，不消耗查询配额；关闭 `prComments`（`--pr-comments off`）则跳过本地 PR 评论状态机同步（`github` 开启时仍会拉取 PR 基础与评审详情）。

## 2. 自定义剧本（`recipes/<slug>.md`）

`recipes/` 属于秘书自由写作区，可直接用 `write_file` / `edit_file` 创建和迭代工作流剧本。下次在同工作台进入 `/secretary` 时，按需读取对应 `recipes/<slug>.md` 即可复用约定流程。

### 示例 A：纯 Orca 派单工作台（`recipes/orca-only-dispatch.md`）

```markdown
# 纯 Orca 派单工作台

## 适用配置
- 已执行：`secretaryctl.py config set --workbench . --orca on --github off --linear off --pr-comments off`

## 固定流程
1. 进入 `/secretary` 后执行 `radar refresh --workbench . --with-screens`，仅同步本地 Orca worktrees 与终端状态。
2. 结合 `item list --workbench . --status open` 与 `employee list --workbench .` 输出两张表：
   - 活跃员工进展表（worktree、branch、agentStatus、最近屏幕尾部摘要）
   - 本地待办与跟进表
3. 派发新任务时省略 `--execute` 即默认预演，确认后加 `--execute`；完成后用 `employee report` 闭环。
```

### 示例 B：每周 Linear + PR 进度简报（`recipes/weekly-linear-pr-brief.md`）

```markdown
# 每周 Linear + PR 进度简报

## 适用配置
- 已执行：`secretaryctl.py config set --workbench . --orca on --github on --linear on --pr-comments on --linear-team ENG`

## 固定流程
1. 刷新 GitHub PR 与 Orca：`secretaryctl.py radar refresh --workbench . --scope involves`
2. 用 Linear MCP 拉取 `assignee="me"` 的活跃事项快照（上限 20 条，排除 Done/Canceled），写入 `inbox/linear.json` 后执行 `secretaryctl.py radar ingest-linear --workbench . --file inbox/linear.json --replace` 导入（当事项变为 Done/Canceled 时，下次快照同步自然移出活跃雷达，避免陈旧滞留）。
3. 执行 `secretaryctl.py radar summary --workbench . --mode brief --max-chars 4000`。
4. 按「本周已完成 / 进行中与 PR 状态 / 下周重点 / Needs Human（置底）」四段整理后写入 `notes/weekly-YYYY-MM-DD.md` 并交付用户。
```

## 3. 复用与维护约定

- 每次在同一工作台执行 `/secretary` 时，先检查 `recipes/` 下是否存在对应剧本；若用户提出新的固定偏好（如默认过滤某个 Linear 团队或调整简报段落），优先更新 `recipes/<slug>.md` 与 `config set`，确保跨会话稳定复用。
- `recipes/` 与 `notes/`、`inbox/` 同属工作台自由写作区，可直接使用 `write_file` / `edit_file` 维护，无需经 `secretaryctl.py`。
