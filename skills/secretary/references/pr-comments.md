# PR 评论分诊与闭环参考（Secretary 内置）

所有 PR 评论同步、派单、双向信箱回收、状态机与回复动作均通过 `secretaryctl.py` 完成。以下命令中 `--workbench` 均为可选（在已初始化工作台目录中自动检测 `.secretary/workbench.json`）。

## 1. 只读同步与列表查看

```bash
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py radar refresh
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py pr list-comments [--status pending|dispatched|awaiting_reviewer|needs_human|auto_fixed|resolved|ignored] [--pr-url <url>]
```

## 2. CI 与评论边界速查

- **CI 判定仅看必选检查**：只关注 PR 的 `requiredChecks` 与 `mergeStateStatus`，**不得**因可选 check（如 `codecov/patch`）失败而误判 PR 阻塞。
- **过时定位回退**：当 `isOutdated` 为真且 `line` 为 `null` 时，读取 `originalLine`。
- **Stacked PR**：`reviewDecision` 为 `null` 不等价于审批未通过。
- **严格区分评论类型（严禁对 `IssueComment` 误 resolve）**：
  - `ReviewThread`（ID 形如 `PRRT_...`）：支持回复并 resolve。
  - `IssueComment`（ID 形如 `IC_...`）：普通 PR 评论，**没有 thread，严禁调用 `reply-thread` 或尝试 resolve**。

## 3. 指纹防并发覆盖与终态保护

更新任何评论状态时，**优先直接复制 `pr list-comments` 返回的 `key`**（如 `<repo>#<num>:thread:<PRRT_...>` 或 `<repo>#<num>:issue_comment:<IC_...>`）作为 `--id`，并**必须**携带列表返回的 `fingerprint` 作为 `--expected-fingerprint`，防止评论已更新或已进入终态（`resolved`、`auto_fixed`、`ignored`）时被旧状态覆盖：

```bash
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py pr mark-comment \
  --id "<key>" \
  --status <pending|dispatched|awaiting_reviewer|needs_human|auto_fixed|resolved|ignored> \
  --expected-fingerprint "<fp1:...>" \
  [--note "<原因与摘要>"]
```

## 4. 经 Rex + 双向信箱派发修复 vs 转人工

秘书本人**严禁**读目标仓库代码 diff、直接修代码、直接 `git worktree add|remove` 或 `rex send` 敲键盘。若本地 Git worktree 尚未绑定 PR，先用 `worktree link` 绑定，再通过顶层 `dispatch` 派单（不确定时先加 `--dry-run` 预演；仅需核实不改码时加 `--read-only`，允许本地验证但禁止推送时加 `--no-push`）：

```bash
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py worktree link --worktree <selector> --pr <PR_SPEC>
python3 <PLUGIN_ROOT>/scripts/secretaryctl.py dispatch --pr <PR_SPEC> --task check-comments \
  [--thread-id <PRRT_...>] [--comment-id <IC_...>] [--read-only | --no-push] [--queue] [--dry-run]
```

派单后按双向信箱闭环回收结果：
1. 等待 `antigravity` 员工回报时，用 `run_command(WaitMsBeforeAsync=500, IsDaemon=false)` 挂起 `python3 <PLUGIN_ROOT>/scripts/secretaryctl.py mail watch`。
2. 唤醒后执行 `python3 <PLUGIN_ROOT>/scripts/secretaryctl.py mail claim` 读取员工实证（绝不从终端屏幕猜结果）。
3. 若需补充核查或放开下一阶段权限，用 `mail send --to <E-xxx|addr> --text "..."` 追问（底层默认全只读，按需显式传 `--edit`/`--commit`/`--push`/`--github-write`）。

下游遵循 **`plan -> work -> cross review`** 及三项核查门禁：
1. 核实评论指出的问题在代码/diff 中属实；
2. 判断修复建议非过度防御；
3. 判断问题由当前 PR 引入或放大（`git diff <baseRefName>...HEAD`）。

### 分流结果处理

- **三项均满足**：下游 worktree 员工在授权内完成最小化修复、验证与交叉审查并 `git commit` + `git push`，经 `mail claim` 核实回传实证后，按类型回写：
  - `ReviewThread`（`PRRT_...`）：
    ```bash
    python3 <PLUGIN_ROOT>/scripts/secretaryctl.py pr reply-thread --thread-id <PRRT_...> --body "<修复说明与 commit>" --resolve
    python3 <PLUGIN_ROOT>/scripts/secretaryctl.py pr mark-comment --id "<key>" --status auto_fixed --expected-fingerprint "<fp>" --note "<commit/说明>"
    ```
  - `IssueComment`（`IC_...`，**严禁 resolve**）：
    ```bash
    python3 <PLUGIN_ROOT>/scripts/secretaryctl.py pr reply-comment --repo <owner/name> --pr <num> --body "<修复说明与 commit>"
    python3 <PLUGIN_ROOT>/scripts/secretaryctl.py pr mark-comment --id "<key>" --status auto_fixed --expected-fingerprint "<fp>" --note "<commit/说明>"
    ```
- **任一不满足或存在歧义/阻塞**：严禁改代码或向 GitHub 回复，立即标记为 `needs_human`：
  ```bash
  python3 <PLUGIN_ROOT>/scripts/secretaryctl.py pr mark-comment --id "<key>" --status needs_human --expected-fingerprint "<fp>" --note "<unverified|over_defensive|not_introduced_by_pr|ambiguous|blocked>: <结论与证据>"
  ```
  并在向用户汇报时将所有 `needs_human` 事项**置底**列出，附 PR/评论链接、原因及确认后的 `mark-comment` 处理建议（`resolved` 或 `ignored`）：

  ```markdown
  ### Needs Human
  - [owner/repo#42](https://github.com/owner/repo/pull/42) (`PRRT_...`): `over_defensive` — 建议增加的空指针分支已被上游 schema 保证非空。
    - 确认无需修改后可执行：`secretaryctl.py pr mark-comment --id "owner/repo#42:thread:PRRT_..." --status ignored --expected-fingerprint "fp1:..."`
  ```

## 5. 状态机速查

| 状态 | 含义 | 是否终态 |
| --- | --- | --- |
| `pending` | 新发现待分诊 | 否 |
| `dispatched` | 已派发下游 worktree 员工 | 否 |
| `awaiting_reviewer` | 已回复等待 reviewer 确认 | 否 |
| `needs_human` | 门禁未通过或阻塞，置底人工处理 | 否 |
| `auto_fixed` | 下游已修复并回写 | 是（受终态保护） |
| `resolved` / `ignored` | 已解决或人工确认忽略 | 是（受终态保护） |
