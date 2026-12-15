# 用 Git 与 Rex 启动和回收员工

秘书仅在准备、登记和获准回收员工目录时使用 Git 与 Rex；仓库读写、代码排查、测试与所有项目/外部变更一律派给员工（外部平台只读查询由秘书直接完成）。所有员工目录都必须位于本工作台 `worktrees/` 目录下，不通过符号链接绕出桌外。

## 1. 准备目录

- **目标版本未知（先只读调查）**：若仅需查 GitHub PR/分支/head SHA 等外部元信息，秘书可直接用 `gh` 只读查证；仅当需要仓库级只读调查时，再在本桌 `worktrees/` 下新建普通空目录（无需 Git），登记并派员工核对源仓、分支、当前 head SHA 与现状，回报证据后再建工作树。
- **目标版本已核实**：在本桌根目录为可信仓库创建分离工作树（`$repo` 为仓库绝对路径，`$sha` 为本地已有完整提交哈希，目标路径须空闲）：

```bash
git -C "$repo" worktree add --detach "$PWD/worktrees/app-42" "$sha"
```

## 2. 登记并用 Rex 启动 AGY 员工

调用 `employee register` 仅登记地址并返回 `{id, cwd, argv}`，不会自动启动进程。生成的 `argv` 默认通过 `-i` 引导语显式激活强制 `/swarm` 协调模式（无需额外 CLI 参数），且默认不硬编码 `--mode auto`；若需员工自动批准工具，可按需追加 `--agy-arg --mode --agy-arg auto`。

用下方 Python 片段在本桌根目录严格按 `employee register` → `mail send`（发送初始任务信）→ `rex run`（拉起员工会话）顺序完成派工（`$ctl` 为 `scripts/secretaryctl.py` 绝对路径），避免员工首轮立即 `mail claim` 早于 `mail send` 到达的竞态。该片段原样逐项透传 `argv`，**不打印 `generation` 或身份参数**，也不模拟键入：

```bash
python3 -B - "$ctl" "$PWD/worktrees/app-42" "$sha" <<'PY'
import json, subprocess, sys
ctl, tree, sha = sys.argv[1:]

def run_ctl(*args):
    p = subprocess.run([sys.executable, "-B", ctl, *args], text=True, stdout=subprocess.PIPE)
    reply = json.loads(p.stdout)
    if p.returncode or not reply.get("ok"):
        raise SystemExit(reply.get("error", args[0]))
    return reply["data"]

head = subprocess.check_output(["git", "-C", tree, "rev-parse", "HEAD"], text=True).strip()
if head != sha:
    raise SystemExit("HEAD 与目标提交不符")

worker = run_ctl("employee", "register", "--path", tree, "--sha", sha)
# 需要自动批准时可追加: "--agy-arg", "--mode", "--agy-arg", "auto"
print("employee_id:", worker["id"], flush=True)

run_ctl("mail", "send", "--to", worker["id"], "--text", f"只读检查目标提交 {sha} 的失败测试并回报证据。")

created = subprocess.check_output(
    ["rex", "run", "-c", worker["cwd"], "--focus=false", "--json", "--shell=none", "--", *worker["argv"]],
    text=True,
)
print("rex_block:", json.loads(created)["block_ids"][0], flush=True)
PY
```

不确定当前 Rex Session 时，先用 `rex whoami --json` 或 `rex ls --json` 核实，必要时在 `rex run` 后加 `-s <SESSION_ID>`。启动后若无其他安排，直接挂起一次性后台 `mail watch` 等待回信，不轮询、不盯终端。

## 3. 失联换代与授权回收

- **核查与换代**：确有异常时用 `rex block call -b "$block" process` 核对进程，用 `mail inbox --with <ID>` 查收发记录。确认不会并发写同一目录时，可用 `employee register --path "$tree" --replace <OLD_ID>` 原地换代（若该目录曾被删除重建，须先 `employee retire --id <OLD_ID>` 再重新 `register`）。换代与退场都会退回未领信件，但不会强杀旧进程，也不会继承旧授权。
- **授权回收工作树**：仅在用户明确授权后回收指定树。先派员工核实并回报路径、在途改动（含未跟踪与忽略文件）及未保留提交；确认安全后执行 `employee retire --id <ID>`，再用 `git -C "$repo" worktree remove "$tree"` 移除工作树，切勿强删丢失成果。只撤销邮箱地址时仅执行 `employee retire`。
