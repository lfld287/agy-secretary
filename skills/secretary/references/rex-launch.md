# 用 Git 与 Rex 启动和回收员工

秘书仅在准备、登记和获准回收员工目录时使用 Git 与 Rex；仓库读写、代码排查、测试与所有项目/外部变更一律派给员工（外部平台只读查询由秘书直接完成）。所有员工目录都必须位于本工作台 `worktrees/` 目录下，不通过符号链接绕出桌外。员工默认通过 `-i` 引导语显式激活强制 `/swarm` 协调模式，不硬编码 `--mode auto`。

## 1. 首选一站式派工（`employee launch`）

直接用 `employee launch` 在单次事务内完成建树（可选）、登记、发信与 Rex 拉起，避免员工首轮 `mail claim` 早于 `mail send` 到达的竞态：

- **普通目录核对**（目标版本未知、仅需在普通目录核对仓库信息时，省略 `--repo`/`--sha`）：

```bash
python3 -B "$ctl" employee launch \
  --path "$PWD/worktrees/probe-42" \
  --text "核对源仓、分支与当前 HEAD SHA 并回报证据。"
```

- **分离工作树派工**（目标版本已核实，`$repo` 为本地仓库路径，`$sha` 为完整提交哈希）：

```bash
python3 -B "$ctl" employee launch \
  --path "$PWD/worktrees/app-42" --repo "$repo" --sha "$sha" \
  --source-repo org/repo --ref main \
  --text "检查目标提交 $sha 的失败测试并修复，暂不推送远端。"
```

- **`--auto` 与 `--rex-session`**：`--auto` 为 `--agy-arg --mode --agy-arg auto` 的便捷写法（默认关闭，仍强制 `/swarm` 协调模式）。不确定当前 Rex Session 时，先用 `rex whoami --json` 或 `rex ls --json` 核实，再按需传 `--rex-session <SID>`。
- **失败自动回滚/退场语义**：预检失败零副作用；建树或单事务落盘失败自动清理自建工作树与空目录（若目录已被并发登记则保留）；`rex run` 启动失败自动 `retire` 刚登记员工（仅在非超时、`rex` 未成功退出、`retire` 成功且目录未被并发登记时清理自建工作树/目录；超时、`rex` 退出码为 0 但输出异常、`retire` 失败或目录已被并发登记时均保留工作树）。启动后若无其他安排，直接挂起一次性后台 `mail watch` 等待回信，不轮询、不盯终端。

## 2. 失联换代、排障、盘点与工作树回收

- **排障与换代顺序**：确有异常时用 `rex block call -b "$block" process` 核对进程，用 `mail inbox --with <ID>` 查收发记录。`--replace <OLD_ID>` 仅匹配当前仍处于 `registered` 状态的员工 ID，因此**不可**先 `retire` 再执行 `launch --replace`。
  - **推荐顺序（`/secretary tidy` 换班统一采用）**：先执行 `employee retire --id <OLD_ID> --close-block`，**立即保存并核对返回的 `returned` 业务未领信**（无论关块是否成功均不跳过），再确认 `blockClose.closed == true`（关块失败时先排查后用 `employee close-block --id <OLD_ID>` 重试；缺失 `blockId` 或无法自动关块时，须核实旧进程已退出且目录无活跃写手），最后再执行 `employee launch --path "$tree" --text "..."`（**不传 `--replace`**）。
  - **非 `tidy` 特殊场景的原位替换**：仅在明确非 `tidy` 换班、无需承接 `returned` 信件且确认无并发写同一目录时，才可直接执行 `employee launch --path "$tree" --replace <OLD_ID> --text "..."`（或 `employee register --path "$tree" --replace <OLD_ID>`），随后紧跟 `employee close-block --id <OLD_ID>` 关闭旧块（若目录曾被删除重建，须先 `employee retire --id <OLD_ID>` 再重新登记）。
  换代与退场都会退回未领信件，不继承旧信箱地址；`--close-block` 与 `close-block` 仅关闭 Rex 块，不删除工作树。
- **日常盘点与工作树回收**：日常员工退场、高上下文换班与已合入 worktree 盘点见 [tidy.md](tidy.md)（`/secretary tidy`），通过 `ctl view` 与只读 `git` / `gh` 命令盘点 `worktrees/` 下的已合入候选；**仅在用户逐项明确确认后**，复核无在途员工占用且当前分支/`HEAD` 与干净状态未漂移，再执行 `git -C "$repo" worktree remove "$tree"`（裸仓用 `git --git-dir "$commonDir" worktree remove "$tree"`），绝不默认加 `--force` 强删丢失成果。只撤销邮箱地址时仅执行 `employee retire --id <ID>`（按需加 `--close-block`）。

## 3. 底层手动拆步参考（仅特殊排障时使用）

仅当需要手动干预中间步骤时，严格按 `git worktree add` → `employee register` → `mail send` → `rex run` 顺序执行，原样逐项透传 `argv`，**不打印 `generation` 或身份参数**，也不模拟键入：

```bash
git -C "$repo" worktree add --detach "$PWD/worktrees/app-42" "$sha"
python3 -B "$ctl" employee register --path "$PWD/worktrees/app-42" --sha "$sha"
python3 -B "$ctl" mail send --to "$emp_id" --text "核对目标提交 $sha 并回报证据。"
rex run -c "$emp_cwd" --focus=false --json --shell=none -- "${argv[@]}"
```
