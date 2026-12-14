from __future__ import annotations

import json
import os
import re
import sys
from typing import Any

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_PLUGIN_ROOT = os.path.dirname(_SCRIPT_DIR)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

_ENTER_CMD_RE = re.compile(r"^/(?:agy-secretary:)?secretary(?:\s+(.*))?$")
_EXIT_CMD_RE = re.compile(r"^/(?:agy-secretary:)?secretary\s+(?:exit|off)(?:\s|$)")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

_FREE_WRITE_DIRS = frozenset({"inbox", "notes", "recipes"})
_SECRETARY_DIR = ".secretary"
_WORKBENCH_CONFIG = "workbench.json"
_LEDGER_FILE = "ledger.json"
_RENDERED_VIEWS = frozenset({"DASHBOARD.md", "TASKS.md", "EMPLOYEES.md"})

_EMP_ENV_KEYS = ("AGY_SECRETARY_ID", "AGY_SECRETARY_GENERATION", "AGY_SECRETARY_ROOT")
_EMP_MAIL_WAKE_MSG = (
    "[agy-secretary] 信箱有待领新信件，请运行本插件的 secretaryctl.py mail claim 查看并处理。"
)
_SECRETARY_MAIL_WAKE_MSG = (
    "[agy-secretary] 秘书信箱有员工新回信，请运行本插件的 secretaryctl.py mail claim 查看并处理。"
)
_EMP_STOP_MAIL_REASON = "信箱刚收到新信件，请先运行本插件的 secretaryctl.py mail claim 查看并处理。"
_EMP_STOP_WATCH_REASON = (
    "结束等待前请使用 run_command(WaitMsBeforeAsync=500, IsDaemon=false) "
    "运行本插件的 secretaryctl.py mail watch 挂起一次性信箱监听，以便后续零敲键唤醒。"
)
_SECRETARY_STOP_MAIL_REASON = "员工刚回信，请先运行本插件的 secretaryctl.py mail claim 查看。"

_GIT_WORKTREE_WRITE_SUBS = frozenset({"add", "remove", "prune", "move", "lock", "unlock", "repair"})
_REX_VALUE_OPTS = frozenset(
    {"-s", "--session", "--socket", "-S", "--server", "-C", "--client", "--timeout", "--color"}
)
_REX_ASK_SUBS = frozenset({"send", "send-key", "run"})

_GIT_VALUE_OPTS = frozenset(
    {"-C", "-c", "--git-dir", "--work-tree", "--namespace", "--super-prefix", "--config-env", "--exec-path"}
)
_GIT_WRITE_SUBS = frozenset(
    {
        "commit",
        "push",
        "checkout",
        "switch",
        "reset",
        "rebase",
        "merge",
        "cherry-pick",
        "apply",
        "am",
        "add",
        "rm",
        "mv",
        "restore",
        "clean",
        "pull",
        "revert",
        "init",
        "clone",
    }
)
_GIT_STASH_WRITE_SUBS = frozenset({"push", "pop", "apply", "drop", "clear", "save", "branch"})
_GIT_BRANCH_RO_SHORT_CHARS = frozenset("arvlqi")
_GIT_BRANCH_RO_NOARG_FLAGS = frozenset(
    {
        "--all",
        "--remotes",
        "--verbose",
        "--list",
        "--show-current",
        "--quiet",
        "--ignore-case",
        "--color",
        "--no-color",
        "--column",
        "--no-column",
        "--abbrev",
        "--no-abbrev",
        "--merged",
        "--no-merged",
        "--contains",
        "--no-contains",
        "--points-at",
    }
)
_GIT_BRANCH_RO_LIST_FLAGS = frozenset(
    {"--list", "--merged", "--no-merged", "--contains", "--no-contains", "--points-at"}
)
_GIT_BRANCH_RO_EQ_FLAGS = frozenset(
    {
        "--merged",
        "--no-merged",
        "--contains",
        "--no-contains",
        "--points-at",
        "--sort",
        "--format",
        "--color",
        "--column",
        "--abbrev",
    }
)
_GIT_BRANCH_RO_REQ_VAL_FLAGS = frozenset({"--sort", "--format"})
_GIT_CONFIG_RO_FLAGS = frozenset({"--get", "--get-all", "--get-regexp", "--list", "-l"})
_GIT_CONFIG_WRITE_FLAGS = frozenset(
    {"--unset", "--unset-all", "--add", "--replace-all", "--rename-section", "--remove-section", "--edit", "-e"}
)

_NODE_PKG_MANAGERS = frozenset({"npm", "pnpm", "yarn", "bun"})
_NODE_PKG_WRITE_SUBS = frozenset(
    {
        "test",
        "t",
        "build",
        "install",
        "i",
        "ci",
        "run",
        "add",
        "remove",
        "rm",
        "uninstall",
        "update",
        "upgrade",
        "publish",
        "exec",
        "dlx",
        "create",
        "init",
        "link",
        "unlink",
    }
)
_CARGO_WRITE_SUBS = frozenset({"build", "b", "test", "t", "run", "r", "check", "c", "install", "add", "remove"})
_GO_WRITE_SUBS = frozenset({"test", "build", "run", "install"})
_UV_WRITE_SUBS = frozenset({"sync", "add", "remove"})
_BUILD_TOOLS = frozenset({"make", "mvn", "gradle", "gradlew"})

_FIND_DANGEROUS_FLAGS = frozenset(
    {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprintf", "-fprint0", "-fls"}
)
_DENIED_FILE_CMDS = frozenset({"patch", "chmod", "chown", "truncate", "ln"})
_FILE_WRITE_CMDS = frozenset({"tee", "rm", "mv", "cp", "touch"})
_SHELL_BINS = frozenset({"sh", "bash", "zsh", "dash", "ksh"})


def _plugin_root() -> str:
    env_root = os.environ.get("PLUGIN_ROOT", "").strip()
    return os.path.abspath(env_root) if env_root else _PLUGIN_ROOT


def _session_file_path(payload: dict[str, Any]) -> str:
    art_dir = str(payload.get("artifactDirectoryPath") or "").strip()
    if art_dir:
        return os.path.join(os.path.abspath(art_dir), "scratch", "secretary_session.json")
    plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    if not plugin_data:
        plugin_data = os.path.expanduser("~/.local/state/agy-secretary")
    conv_id = re.sub(r"[^A-Za-z0-9._-]", "_", payload["conversationId"])
    return os.path.join(os.path.abspath(plugin_data), "sessions", f"{conv_id}.json")


def _default_session(conv_id: str) -> dict[str, Any]:
    return {
        "schemaVersion": 2,
        "conversationId": conv_id,
        "workbenchRoot": None,
        "maxObservedSteps": 0,
        "injectedBuckets": {},
    }


def _load_active_session(path: str, conv_id: str, *, entering: bool = False) -> dict[str, Any] | None:
    # Never replace a broken or foreign session with an ACTIVE default. Only an
    # explicit entry may create one in a vacant slot or replace legacy INACTIVE.
    if not os.path.lexists(path):
        return _default_session(conv_id) if entering else None
    if os.path.islink(path) or not os.path.isfile(path):
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("state") == "INACTIVE" and data.get("conversationId", conv_id) == conv_id:
        return _default_session(conv_id) if entering else None

    # Existing v2 sessions have no explicit state field.
    steps = data.get("maxObservedSteps")
    buckets = data.get("injectedBuckets")
    if (
        data.get("conversationId") != conv_id
        or type(data.get("schemaVersion")) is not int
        or data["schemaVersion"] != 2
        or data.get("state", "ACTIVE") != "ACTIVE"
        or type(steps) is not int
        or steps < 0
        or not isinstance(buckets, dict)
        or "workbenchRoot" not in data
    ):
        return None
    root = data["workbenchRoot"]
    if root is not None and not (
        isinstance(root, str) and root.isprintable() and os.path.isabs(root) and os.path.normpath(root) == root
    ):
        return None
    if "urgent_due" in buckets:
        due = buckets["urgent_due"]
        if not isinstance(due, dict) or not all(isinstance(due.get(k), str) for k in ("ts", "hash")):
            return None
    if "lastSeenMailSeq" in data:
        mail_seq = data["lastSeenMailSeq"]
        if type(mail_seq) is not int or mail_seq < 0:
            return None
    return data


def _save_session(path: str, session: dict[str, Any]) -> None:
    import state_store

    state_store.atomic_write_json(path, session)


def _inject(text: str) -> dict[str, Any]:
    return {
        "injectSteps": [{"systemMessage": {"systemMessage": text}}],
        "terminationBehavior": "",
    }


def _resolve_safe_path(raw_path: str, base_dir: str) -> str:
    """Resolve raw_path component-by-component, following symlinks BEFORE collapsing '..'."""
    p = os.path.expanduser(raw_path)
    if os.path.isabs(p):
        cur = os.path.sep
    else:
        cur = os.path.realpath(base_dir)
    queue = [part for part in p.split(os.sep) if part and part != "."]
    symlinks_followed = 0
    while queue:
        part = queue.pop(0)
        if not part or part == ".":
            continue
        if part == "..":
            cur = os.path.dirname(cur)
            continue
        candidate = os.path.join(cur, part)
        if os.path.islink(candidate):
            symlinks_followed += 1
            if symlinks_followed > 40:
                raise ValueError(f"Too many symlink levels resolving {raw_path!r}")
            target = os.readlink(candidate)
            target_parts = [tp for tp in target.split(os.sep) if tp and tp != "."]
            if os.path.isabs(target):
                cur = os.path.sep
            queue = target_parts + queue
        else:
            cur = candidate
    return cur


def _is_within_dir(target_real: str, root_real: str) -> bool:
    rel = os.path.relpath(target_real, root_real)
    return rel != ".." and not rel.startswith(".." + os.sep) and not os.path.isabs(rel)


def _check_write_path(
    raw_path: str,
    cwd: str,
    workbench_root: str | None,
    artifact_dir: str,
    session_path: str,
) -> dict[str, str]:
    if not raw_path or not isinstance(raw_path, str):
        return {"decision": "deny", "reason": "缺少目标文件路径，秘书模式下拒绝写入。"}

    wb_real = os.path.realpath(workbench_root) if workbench_root else ""
    base_dir = os.path.realpath(cwd) if cwd else (wb_real or os.getcwd())
    try:
        resolved = _resolve_safe_path(raw_path, base_dir)
    except ValueError as exc:
        return {"decision": "deny", "reason": f"路径解析失败，拒绝写入：{exc}"}

    session_real = os.path.realpath(session_path)
    if resolved == session_real:
        return {
            "decision": "deny",
            "reason": "禁止直接修改 secretary_session.json 会话状态文件。",
        }

    resolved_parts = [p for p in resolved.split(os.sep) if p]
    if _SECRETARY_DIR in resolved_parts:
        return {
            "decision": "deny",
            "reason": "禁止直接修改 .secretary/ 内部状态文件，请通过 secretaryctl.py 操作。",
        }

    if artifact_dir:
        art_real = os.path.realpath(artifact_dir)
        if _is_within_dir(resolved, art_real):
            return {"decision": "allow"}

    if wb_real and _is_within_dir(resolved, wb_real) and resolved != wb_real:
        rel = os.path.relpath(resolved, wb_real)
        parts = rel.split(os.sep)
        if rel in _RENDERED_VIEWS:
            return {
                "decision": "deny",
                "reason": f"禁止直接编辑渲染视图 {rel}，请通过 secretaryctl.py 更新账本后由 tidy 自动渲染。",
            }
        if parts[0] in _FREE_WRITE_DIRS and len(parts) >= 2:
            return {"decision": "allow"}
        if len(parts) == 1 and rel not in ("archive", "worktrees", *_FREE_WRITE_DIRS):
            import workbench

            if workbench._find_enclosing_git(wb_real) is None:
                return {"decision": "allow"}
        return {
            "decision": "deny",
            "reason": f"秘书模式仅允许在工作台允许写作区或 artifact 目录内写入，拒绝写入：{rel}。",
        }

    return {
        "decision": "deny",
        "reason": f"秘书模式禁止向允许写作区之外写入文件：{raw_path}。",
    }


def _is_python_bin(token: str) -> bool:
    base = os.path.basename(token)
    return base in ("python", "python3") or bool(re.fullmatch(r"python3(?:\.\d+)+", base))


def _looks_like_secretaryctl_cmd(tokens: list[str]) -> bool:
    return (
        len(tokens) >= 2
        and _is_python_bin(tokens[0])
        and os.path.basename(tokens[1]) == "secretaryctl.py"
    )


def _is_secretaryctl_cmd(tokens: list[str], cwd: str = "") -> bool:
    if not _looks_like_secretaryctl_cmd(tokens):
        return False
    expected = os.path.realpath(os.path.join(_plugin_root(), "scripts", "secretaryctl.py"))
    base_dir = os.path.realpath(cwd) if cwd else os.getcwd()
    try:
        actual = _resolve_safe_path(tokens[1], base_dir)
    except ValueError:
        return False
    return actual == expected


def _find_matching_paren(cmd: str, start_idx: int) -> int:
    """Find closing ')' for '$(' starting at start_idx (index of '(')."""
    i = start_idx + 1
    n = len(cmd)
    depth = 1
    in_single = False
    in_double = False
    while i < n:
        ch = cmd[i]
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "'":
            in_single = True
        elif ch == '"':
            in_double = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    raise ValueError("Unclosed '$(' command substitution")


def _find_matching_backtick(cmd: str, start_idx: int) -> int:
    i = start_idx + 1
    n = len(cmd)
    while i < n:
        ch = cmd[i]
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "`":
            return i
        i += 1
    raise ValueError("Unclosed backtick command substitution")


def _parse_command_segments(cmd: str) -> tuple[list[str], list[str]]:
    """Split compound shell command by unquoted separators and extract $(...) / `...` subcommands."""
    segments: list[str] = []
    subcommands: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(cmd)

    def _flush() -> None:
        seg = "".join(buf).strip()
        if seg:
            segments.append(seg)
        buf.clear()

    while i < n:
        ch = cmd[i]
        if in_single:
            buf.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == "\\" and i + 1 < n:
                buf.append(cmd[i : i + 2])
                i += 2
                continue
            if ch == "`":
                end = _find_matching_backtick(cmd, i)
                subcommands.append(cmd[i + 1 : end])
                buf.append("SUBCMD")
                i = end + 1
                continue
            if ch == "$" and i + 1 < n and cmd[i + 1] == "(":
                end = _find_matching_paren(cmd, i + 1)
                subcommands.append(cmd[i + 2 : end])
                buf.append("SUBCMD")
                i = end + 1
                continue
            buf.append(ch)
            if ch == '"':
                in_double = False
            i += 1
            continue

        if ch == "\\" and i + 1 < n:
            buf.append(cmd[i : i + 2])
            i += 2
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if ch == "`":
            end = _find_matching_backtick(cmd, i)
            subcommands.append(cmd[i + 1 : end])
            buf.append("SUBCMD")
            i = end + 1
            continue
        if ch == "$" and i + 1 < n and cmd[i + 1] == "(":
            end = _find_matching_paren(cmd, i + 1)
            subcommands.append(cmd[i + 2 : end])
            buf.append("SUBCMD")
            i = end + 1
            continue
        if ch in (";", "\n", "\r", "(", ")"):
            _flush()
            i += 1
            continue
        if ch == "|":
            _flush()
            i += 2 if (i + 1 < n and cmd[i + 1] in ("|", "&")) else 1
            continue
        if ch == "&":
            if i + 1 < n and cmd[i + 1] == "&":
                _flush()
                i += 2
                continue
            prev_tok = buf[-1] if buf else ""
            next_ch = cmd[i + 1] if i + 1 < n else ""
            if next_ch != ">" and prev_tok not in (">", "<"):
                _flush()
                i += 1
                continue
        buf.append(ch)
        i += 1

    if in_single or in_double:
        raise ValueError("Unclosed quote in command")
    _flush()
    return segments, subcommands


def _read_shell_word(seg: str, idx: int) -> tuple[str, int]:
    """Read one shell word starting at idx (after skipping spaces), unquoting quotes."""
    n = len(seg)
    while idx < n and seg[idx].isspace():
        idx += 1
    if idx >= n:
        return "", idx
    out: list[str] = []
    in_single = False
    in_double = False
    while idx < n:
        ch = seg[idx]
        if in_single:
            if ch == "'":
                in_single = False
            else:
                out.append(ch)
            idx += 1
            continue
        if in_double:
            if ch == "\\" and idx + 1 < n:
                out.append(seg[idx + 1])
                idx += 2
                continue
            if ch == '"':
                in_double = False
            else:
                out.append(ch)
            idx += 1
            continue
        if ch.isspace() or ch in (">", "<"):
            break
        if ch == "\\" and idx + 1 < n:
            out.append(seg[idx + 1])
            idx += 2
            continue
        if ch == "'":
            in_single = True
            idx += 1
            continue
        if ch == '"':
            in_double = True
            idx += 1
            continue
        out.append(ch)
        idx += 1
    return "".join(out), idx


def _scan_and_strip_redirections(
    seg: str,
    cwd: str,
    wb_root: str | None,
    art_dir: str,
    session_path: str,
) -> tuple[str, dict[str, str] | None]:
    """Check unquoted output redirections (ignoring /dev/null and fd dups) and strip them."""
    out: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(seg)

    while i < n:
        ch = seg[i]
        if in_single:
            out.append(ch)
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(seg[i + 1])
                i += 2
                continue
            if ch == '"':
                in_double = False
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            out.append(seg[i : i + 2])
            i += 2
            continue
        if ch == "'":
            in_single = True
            out.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            out.append(ch)
            i += 1
            continue

        # Detect optional fd prefix (digits or &) before output redirection
        redir_start = i
        prefix_len = 0
        if ch == "&" and i + 1 < n and seg[i + 1] == ">":
            prefix_len = 1
        elif ch.isdigit():
            j = i
            while j < n and seg[j].isdigit():
                j += 1
            if j < n and seg[j] in (">", "<") and (i == 0 or seg[i - 1].isspace()):
                prefix_len = j - i

        op_idx = redir_start + prefix_len
        op = ""
        if op_idx < n and seg[op_idx] == ">":
            if op_idx + 1 < n and seg[op_idx + 1] in (">", "|"):
                op = seg[op_idx : op_idx + 2]
            else:
                op = ">"
        elif op_idx < n and seg[op_idx : op_idx + 2] == "<>":
            op = "<>"

        if op:
            after_op = op_idx + len(op)
            target_start = after_op
            if op in (">", ">>") and after_op < n and seg[after_op] == "&":
                if op == ">":
                    k = after_op + 1
                    while k < n and (seg[k].isdigit() or seg[k] == "-"):
                        k += 1
                    if k > after_op + 1 and (k == n or seg[k].isspace()):
                        i = k
                        continue
                target_start = after_op + 1
            target, next_i = _read_shell_word(seg, target_start)
            if not target:
                return seg, {"decision": "ask", "reason": "重定向目标缺失，请人工确认。"}
            if target != "/dev/null":
                check = _check_write_path(target, cwd, wb_root, art_dir, session_path)
                if check["decision"] == "deny":
                    return seg, check
            i = next_i
            continue

        out.append(ch)
        i += 1

    return "".join(out), None


def _strip_env_prefixes(tokens: list[str]) -> list[str]:
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "env":
            i += 1
            while i < n and (tokens[i].startswith("-") or _ENV_ASSIGN_RE.match(tokens[i])):
                if tokens[i] in ("-u", "--unset", "-C", "--chdir") and i + 1 < n:
                    i += 2
                else:
                    i += 1
            continue
        if _ENV_ASSIGN_RE.match(tok):
            i += 1
            continue
        break
    return tokens[i:]


def _is_git_branch_readonly(rest: list[str]) -> bool:
    is_list_mode = False
    j = 0
    m = len(rest)
    while j < m:
        arg = rest[j]
        if arg == "--":
            return is_list_mode or j + 1 >= m
        if arg.startswith("--"):
            if "=" in arg:
                flag = arg.split("=", 1)[0]
                if flag not in _GIT_BRANCH_RO_EQ_FLAGS:
                    return False
                if flag in _GIT_BRANCH_RO_LIST_FLAGS:
                    is_list_mode = True
                j += 1
                continue
            if arg in _GIT_BRANCH_RO_REQ_VAL_FLAGS:
                j += 2
                continue
            if arg in _GIT_BRANCH_RO_NOARG_FLAGS:
                if arg in _GIT_BRANCH_RO_LIST_FLAGS:
                    is_list_mode = True
                j += 1
                continue
            return False
        if arg.startswith("-") and len(arg) > 1:
            if not set(arg[1:]).issubset(_GIT_BRANCH_RO_SHORT_CHARS):
                return False
            if "l" in arg[1:]:
                is_list_mode = True
            j += 1
            continue
        if not is_list_mode:
            return False
        j += 1
    return True


def _check_git(tokens: list[str]) -> dict[str, str] | None:
    i = 1
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "--":
            i += 1
            break
        if tok in _GIT_VALUE_OPTS:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        break
    if i >= n:
        return None
    sub = tokens[i]
    rest = tokens[i + 1 :]
    if sub in _GIT_WRITE_SUBS:
        return {"decision": "deny", "reason": f"秘书模式禁止 Git 写操作：git {sub}。"}
    if sub == "branch":
        if not _is_git_branch_readonly(rest):
            return {"decision": "deny", "reason": "秘书模式禁止 Git 分支写操作，仅允许只读分支查询。"}
    if sub == "config":
        has_ro = False
        for arg in rest:
            if arg == "--":
                break
            if arg in _GIT_CONFIG_WRITE_FLAGS or (
                arg.startswith("-") and not arg.startswith("--") and "e" in arg[1:]
            ):
                return {"decision": "deny", "reason": f"秘书模式禁止 Git 配置写操作：git config {arg}。"}
            if arg in _GIT_CONFIG_RO_FLAGS:
                has_ro = True
        if not has_ro:
            return {"decision": "deny", "reason": "秘书模式仅允许只读 git config 查询。"}
    if sub == "stash":
        sub2 = next((a for a in rest if not a.startswith("-")), None)
        if sub2 is None or sub2 in _GIT_STASH_WRITE_SUBS:
            return {"decision": "deny", "reason": "秘书模式禁止 Git stash 写操作。"}
    if sub == "worktree":
        sub2 = next((a for a in rest if not a.startswith("-")), None)
        if sub2 in _GIT_WORKTREE_WRITE_SUBS:
            return {"decision": "deny", "reason": f"秘书模式禁止 Git worktree 写操作：git worktree {sub2}。"}
    return None


def _check_rex(tokens: list[str]) -> dict[str, str] | None:
    i = 1
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "--":
            i += 1
            break
        if tok in _REX_VALUE_OPTS:
            i += 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        break
    if i >= n:
        return None
    sub = tokens[i]
    if sub in _REX_ASK_SUBS:
        return {
            "decision": "ask",
            "reason": f"秘书模式直接调用 rex {sub} 属于交互写入/启动操作，请改用 secretaryctl.py 或人工确认。",
        }
    return None


def _has_short_flag(tokens: list[str], flag_char: str) -> bool:
    for tok in tokens[1:]:
        if tok == "--":
            break
        if tok.startswith("-") and not tok.startswith("--") and flag_char in tok[1:]:
            return True
    return False


def _first_non_flag(tokens: list[str], start: int = 1) -> str | None:
    for tok in tokens[start:]:
        if tok == "--":
            break
        if not tok.startswith("-"):
            return tok
    return None


def _check_file_write_cmd(
    cmd_name: str,
    tokens: list[str],
    cwd: str,
    wb_root: str | None,
    art_dir: str,
    session_path: str,
) -> dict[str, str] | None:
    targets: list[str] = []
    pos_args: list[str] = []
    after_dd = False
    skip_next = False
    value_flags = {"-t", "--target-directory"}

    for idx, tok in enumerate(tokens[1:], start=1):
        if skip_next:
            skip_next = False
            continue
        if not after_dd and tok == "--":
            after_dd = True
            continue
        if not after_dd and tok.startswith("-"):
            if tok in value_flags and idx + 1 < len(tokens):
                targets.append(tokens[idx + 1])
                skip_next = True
            elif tok.startswith("--target-directory="):
                targets.append(tok.split("=", 1)[1])
            continue
        pos_args.append(tok)

    if cmd_name in ("rm", "touch", "tee", "mv"):
        targets.extend(pos_args)
    elif cmd_name == "cp":
        if len(pos_args) >= 2:
            targets.append(pos_args[-1])
        elif len(pos_args) == 1 and not targets:
            targets.append(".")

    for tgt in targets:
        res = _check_write_path(tgt, cwd, wb_root, art_dir, session_path)
        if res["decision"] == "deny":
            return res
    return None


def _resolve_cd_cwd(tokens: list[str], cwd: str, wb_root: str | None) -> str:
    cd_args: list[str] = []
    after_dd = False
    for tok in tokens[1:]:
        if not after_dd and tok == "--":
            after_dd = True
            continue
        if not after_dd and tok.startswith("-") and tok != "-":
            continue
        cd_args.append(tok)
    target = cd_args[0] if cd_args else "~"
    if target == "-":
        return cwd
    base_dir = os.path.realpath(cwd) if cwd else (os.path.realpath(wb_root) if wb_root else os.getcwd())
    try:
        return _resolve_safe_path(target, base_dir)
    except ValueError:
        return cwd


def _check_segment(
    seg: str,
    cwd: str,
    wb_root: str | None,
    art_dir: str,
    session_path: str,
) -> tuple[dict[str, str], str]:
    import shlex

    cleaned_seg, redir_err = _scan_and_strip_redirections(seg, cwd, wb_root, art_dir, session_path)
    if redir_err is not None:
        return redir_err, cwd

    try:
        tokens = shlex.split(cleaned_seg)
    except ValueError:
        return {"decision": "ask", "reason": "命令语法无法安全解析，请人工确认。"}, cwd

    tokens = _strip_env_prefixes(tokens)
    if not tokens:
        return {"decision": "allow"}, cwd

    # Verified secretaryctl.py: skip scanning its quoted arguments
    if _looks_like_secretaryctl_cmd(tokens):
        if not _is_secretaryctl_cmd(tokens, cwd):
            return {
                "decision": "deny",
                "reason": "拒绝执行非本插件真实路径的 secretaryctl.py 脚本。",
            }, cwd
        return {"decision": "allow"}, cwd

    cmd_base = os.path.basename(tokens[0])

    if cmd_base == "cd":
        return {"decision": "allow"}, _resolve_cd_cwd(tokens, cwd, wb_root)

    if cmd_base == "git":
        git_res = _check_git(tokens)
        if git_res is not None:
            return git_res, cwd
        return {"decision": "allow"}, cwd

    if cmd_base == "rex":
        rex_res = _check_rex(tokens)
        if rex_res is not None:
            return rex_res, cwd
        return {"decision": "allow"}, cwd

    if cmd_base in ("pytest", "py.test") or cmd_base in _BUILD_TOOLS:
        return {"decision": "deny", "reason": f"秘书模式禁止执行业务构建或测试命令：{cmd_base}。"}, cwd

    if cmd_base in _NODE_PKG_MANAGERS:
        sub = _first_non_flag(tokens)
        if sub in _NODE_PKG_WRITE_SUBS:
            return {"decision": "deny", "reason": f"秘书模式禁止执行包管理写/测试命令：{cmd_base} {sub}。"}, cwd

    if cmd_base == "cargo":
        sub = _first_non_flag(tokens)
        if sub in _CARGO_WRITE_SUBS:
            return {"decision": "deny", "reason": f"秘书模式禁止执行 cargo {sub}。"}, cwd

    if cmd_base == "go":
        sub = _first_non_flag(tokens)
        if sub in _GO_WRITE_SUBS:
            return {"decision": "deny", "reason": f"秘书模式禁止执行 go {sub}。"}, cwd

    if cmd_base in ("pip", "pip3"):
        sub = _first_non_flag(tokens)
        if sub in ("install", "uninstall"):
            return {"decision": "deny", "reason": f"秘书模式禁止执行 {cmd_base} {sub}。"}, cwd

    if cmd_base == "uv":
        sub = _first_non_flag(tokens)
        if sub in _UV_WRITE_SUBS:
            return {"decision": "deny", "reason": f"秘书模式禁止执行 uv {sub}。"}, cwd

    if cmd_base in ("sed", "perl", "ruby"):
        if _has_short_flag(tokens, "i") or any(
            t == "--in-place" or t.startswith("--in-place=") for t in tokens[1:]
        ):
            return {"decision": "deny", "reason": f"秘书模式禁止原地编辑命令：{cmd_base} -i。"}, cwd

    if cmd_base == "find":
        for tok in tokens[1:]:
            if tok in _FIND_DANGEROUS_FLAGS:
                return {"decision": "deny", "reason": f"秘书模式禁止破坏性 find 参数：{tok}。"}, cwd

    if cmd_base in _SHELL_BINS and _has_short_flag(tokens, "c"):
        return {"decision": "deny", "reason": f"秘书模式禁止 shell 间接执行：{cmd_base} -c。"}, cwd

    if cmd_base == "eval":
        return {"decision": "deny", "reason": "秘书模式禁止 eval 间接执行。"}, cwd

    if cmd_base in _DENIED_FILE_CMDS:
        return {"decision": "deny", "reason": f"秘书模式禁止文件修改命令：{cmd_base}。"}, cwd

    if cmd_base in _FILE_WRITE_CMDS:
        fw_res = _check_file_write_cmd(cmd_base, tokens, cwd, wb_root, art_dir, session_path)
        if fw_res is not None:
            return fw_res, cwd

    if _is_python_bin(tokens[0]):
        py_mod: str | None = None
        py_mod_args: list[str] = []
        idx = 1
        while idx < len(tokens):
            tok = tokens[idx]
            if tok == "--":
                break
            if tok in ("-W", "-X", "--check-hash-based-pycs"):
                idx += 2
                continue
            if tok.startswith(("-W", "-X")):
                idx += 1
                continue
            if tok == "-m":
                if idx + 1 < len(tokens):
                    py_mod = tokens[idx + 1]
                    py_mod_args = tokens[idx + 2 :]
                break
            if tok.startswith("-") and not tok.startswith("--"):
                found_stop = False
                for ci, ch in enumerate(tok[1:], start=1):
                    if ch == "c":
                        return {"decision": "ask", "reason": "内联 Python 脚本执行，请人工确认。"}, cwd
                    if ch == "m":
                        after_m = tok[ci + 1 :]
                        if after_m:
                            py_mod = after_m
                            py_mod_args = tokens[idx + 1 :]
                        elif idx + 1 < len(tokens):
                            py_mod = tokens[idx + 1]
                            py_mod_args = tokens[idx + 2 :]
                        found_stop = True
                        break
                if found_stop:
                    break
                idx += 1
                continue
            if tok.startswith("--"):
                idx += 1
                continue
            break

        if py_mod in ("pytest", "py.test", "unittest"):
            return {"decision": "deny", "reason": f"秘书模式禁止执行 python -m {py_mod}。"}, cwd
        if py_mod == "pip":
            pip_sub = _first_non_flag(py_mod_args, start=0)
            if pip_sub in ("install", "uninstall"):
                return {"decision": "deny", "reason": f"秘书模式禁止执行 python -m pip {pip_sub}。"}, cwd

    if cmd_base == "node" and (
        _has_short_flag(tokens, "e")
        or _has_short_flag(tokens, "p")
        or any(t in ("--eval", "--print") for t in tokens[1:])
    ):
        return {"decision": "ask", "reason": "内联 Node 脚本执行，请人工确认。"}, cwd

    if cmd_base == "gh" and len(tokens) >= 3 and tokens[1] == "pr" and tokens[2] in ("merge", "close", "ready"):
        return {"decision": "ask", "reason": f"GitHub PR 状态变更操作（gh pr {tokens[2]}），请人工确认。"}, cwd

    return {"decision": "allow"}, cwd


def _check_run_command(
    cmd: str,
    cwd: str,
    wb_root: str | None,
    art_dir: str,
    session_path: str,
) -> dict[str, str]:
    try:
        segments, subcommands = _parse_command_segments(cmd)
    except ValueError as exc:
        return {"decision": "ask", "reason": f"命令包含未闭合引号或无法安全解析的语法（{exc}），请人工确认。"}

    worst: dict[str, str] = {"decision": "allow"}

    def _merge(res: dict[str, str]) -> dict[str, str] | None:
        nonlocal worst
        if res["decision"] == "deny":
            return res
        if res["decision"] == "ask" and worst["decision"] == "allow":
            worst = res
        return None

    for sub in subcommands:
        sub_res = _check_run_command(sub, cwd, wb_root, art_dir, session_path)
        early = _merge(sub_res)
        if early is not None:
            return early

    seg_cwd = cwd
    for seg in segments:
        seg_res, seg_cwd = _check_segment(seg, seg_cwd, wb_root, art_dir, session_path)
        early = _merge(seg_res)
        if early is not None:
            return early

    return worst


def _enter_target(raw_args: str, cwd: str) -> str | None:
    """Resolve a single target for both the binding and brief, never the hook's own cwd."""
    import shlex

    try:
        tokens = iter(shlex.split(raw_args))
        target = None
        for token in tokens:
            if token != "--workbench" and not token.startswith("--workbench="):
                continue
            if target is not None:
                return None
            target = next(tokens, "") if token == "--workbench" else token.split("=", 1)[1]
            if not target.strip() or target.startswith("--"):
                return None
        target = os.path.expanduser(target if target is not None else cwd)
        if not os.path.isabs(target) and not os.path.isabs(cwd):
            return None
        resolved = _resolve_safe_path(target, cwd)
        if not resolved.isprintable() or (os.path.exists(resolved) and not os.path.isdir(resolved)):
            return None
        return resolved
    except (ValueError, OSError):
        return None


def _bound_root(target: str | None) -> str | None:
    if target and os.path.realpath(target) == target:
        if os.path.isfile(os.path.join(target, _SECRETARY_DIR, _WORKBENCH_CONFIG)):
            return target
    return None


def _role_text(root: str | None) -> str:
    import shlex

    skill = os.path.join(_plugin_root(), "skills", "secretary", "SKILL.md")
    if root:
        policy = (
            f"当前绑定工作台：--workbench {shlex.quote(root)}。"
            "遇项目实质变化、用户明确交代或定案，在该台先查后择要更新记录，无变化不写。"
        )
    else:
        policy = "未绑定工作台，不持久化项目或用户记录。"
    return f"本轮你是秘书（ACTIVE）。{policy}规则缺失时按需读 {skill}，不重跑启动。"


def _build_reanchor_text(workbench_root: str | None) -> str:
    urgent_str = "无"
    emp_str = "无"
    if workbench_root:
        import state_store
        import workbench

        ledger_path = os.path.join(workbench_root, _SECRETARY_DIR, _LEDGER_FILE)
        ledger, _ = state_store.load_json_safe(ledger_path, dict)
        urgent_items = [
            it
            for it in (ledger.get("items") or [])
            if it.get("status") not in workbench.ITEM_TERMINAL_STATUSES and it.get("priority") == "urgent"
        ]
        active_emps = [
            e
            for e in (ledger.get("employees") or [])
            if e.get("status") not in workbench.EMPLOYEE_TERMINAL_STATUSES
        ]
        urgent_str = ", ".join(f"{it.get('id')}:{it.get('title')}" for it in urgent_items[:5]) or "无"
        emp_str = ", ".join(f"{e.get('id')}:{e.get('status')}" for e in active_emps[:5]) or "无"

    return (
        "<agy-secretary_reanchor>\n"
        "核心红线: 严禁直接修改 .secretary/ 或 DASHBOARD.md/TASKS.md/EMPLOYEES.md；"
        "严禁在外部业务仓写代码/执行构建单测/Git写操作；状态变更统一经 secretaryctl.py。\n"
        f"当前 urgent 事项: {urgent_str}\n"
        f"当前活跃员工: {emp_str}\n"
        "</agy-secretary_reanchor>"
    )


def _evaluate_urgent_l1(
    workbench_root: str, session: dict[str, Any], now_ts: float
) -> tuple[str | None, bool]:
    import hashlib
    import state_store
    import workbench

    sec_dir = os.path.join(workbench_root, _SECRETARY_DIR)
    cfg, _ = state_store.load_json_safe(
        os.path.join(sec_dir, _WORKBENCH_CONFIG), workbench.default_workbench_config
    )
    ledger, _ = state_store.load_json_safe(os.path.join(sec_dir, _LEDGER_FILE), dict)
    cooldowns = cfg.get("cooldowns") or {}
    urgent_cd = int(cooldowns.get("urgentReminderMinutes", 60)) * 60

    buckets: dict[str, Any] = session.setdefault("injectedBuckets", {})
    due_items = [
        it
        for it in workbench._find_due_reminders(ledger.get("items") or [], now_ts)
        if it.get("priority") == "urgent"
    ]
    if not due_items:
        if "urgent_due" in buckets:
            del buckets["urgent_due"]
            return None, True
        return None, False

    sig = hashlib.sha1(
        "|".join(f"{it.get('id')}:{it.get('dueAt') or it.get('snoozeUntil')}" for it in due_items).encode()
    ).hexdigest()[:12]
    prev = buckets.get("urgent_due")
    if isinstance(prev, dict):
        prev_ts = state_store.parse_iso_ts(prev.get("ts"))
        if prev.get("hash") == sig and prev_ts is not None and (now_ts - prev_ts) < urgent_cd:
            return None, False

    titles = "、".join(f"[{it.get('id')}] {it.get('title')}" for it in due_items[:3])
    buckets["urgent_due"] = {"hash": sig, "ts": state_store.utc_now_iso(now_ts)}
    msg = (
        "【秘书 L1 轻量提醒】请在回答用户当前问题后，于文末附注 1–2 行，勿打断当前主题："
        f"紧急到期提醒：{titles}"
    )
    return msg, True


def _resolve_app_data_dir(payload: dict[str, Any] | None = None) -> str:
    env_dir = os.environ.get("AGY_APP_DATA_DIR", "").strip()
    if env_dir:
        return os.path.abspath(os.path.expanduser(env_dir))
    if isinstance(payload, dict):
        art_dir = str(payload.get("artifactDirectoryPath") or "").strip()
        if art_dir:
            abs_art = os.path.abspath(art_dir)
            parent = os.path.dirname(abs_art)
            if os.path.basename(parent) == "brain":
                return os.path.dirname(parent)
    return os.path.expanduser("~/.gemini/antigravity-cli")


def _conv_in_swarm_members(conv_id: str, data: Any) -> bool:
    if isinstance(data, dict):
        members = data.get("members")
        if isinstance(members, (list, dict)):
            return _conv_in_swarm_members(conv_id, members)
        for name, entry in data.items():
            if name == "coordinator":
                continue
            if isinstance(entry, str) and entry == conv_id:
                return True
            if isinstance(entry, dict):
                if entry.get("name") == "coordinator" or entry.get("role") == "coordinator":
                    continue
                for key in ("conversationId", "conversation_id", "id"):
                    if entry.get(key) == conv_id:
                        return True
    elif isinstance(data, list):
        for entry in data:
            if isinstance(entry, str) and entry == conv_id:
                return True
            if isinstance(entry, dict):
                if entry.get("name") == "coordinator" or entry.get("role") == "coordinator":
                    continue
                for key in ("conversationId", "conversation_id", "id"):
                    if entry.get(key) == conv_id:
                        return True
    return False


def _is_subagent_conversation(conv_id: str, payload: dict[str, Any] | None = None) -> bool:
    app_dir = _resolve_app_data_dir(payload)
    if not app_dir or not os.path.isdir(app_dir):
        return False

    db_path = os.path.join(app_dir, "conversation_summaries.db")
    if os.path.isfile(db_path):
        try:
            import sqlite3

            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=0.5)
            try:
                try:
                    cur = con.execute(
                        "SELECT parent_conversation_id FROM conversation_summaries WHERE conversation_id = ? LIMIT 1",
                        (conv_id,),
                    )
                    row = cur.fetchone()
                    if row is not None and str(row[0] or "").strip():
                        return True
                except sqlite3.Error:
                    pass
                try:
                    cur = con.execute(
                        "SELECT parent_id FROM conversation_parents WHERE conversation_id = ? LIMIT 1",
                        (conv_id,),
                    )
                    row = cur.fetchone()
                    if row is not None and str(row[0] or "").strip():
                        return True
                except sqlite3.Error:
                    pass
            finally:
                con.close()
        except Exception:  # noqa: BLE001
            pass

    brain_dir = os.path.join(app_dir, "brain")
    if os.path.isdir(brain_dir):
        try:
            with os.scandir(brain_dir) as entries:
                for entry in entries:
                    if not entry.is_dir():
                        continue
                    members_path = os.path.join(entry.path, ".system_generated", "swarm", "members.json")
                    if not os.path.isfile(members_path):
                        continue
                    try:
                        with open(members_path, encoding="utf-8") as fh:
                            data = json.load(fh)
                    except (OSError, ValueError):
                        continue
                    if _conv_in_swarm_members(conv_id, data):
                        return True
        except OSError:
            pass

    return False


def _handle_employee_hook(event: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Hard-isolated employee branch. Never reads or writes secretary_session.json."""
    if event == "PreToolUse":
        return {}

    conv_id = payload.get("conversationId")
    if not isinstance(conv_id, str) or not conv_id or conv_id != conv_id.strip() or not conv_id.isprintable():
        return {}

    import mailbox

    try:
        caller = mailbox.detect_caller_env(os.environ)
    except mailbox.MailboxAuthError:
        return {}
    if caller.get("role") != "employee":
        return {}

    state_dir = str(caller["root"])
    emp_id = str(caller["id"])
    emp_gen = str(caller["generation"])
    cwd = str(payload.get("cwd") or "")

    if event == "PreInvocation":
        invocation_num = payload.get("invocationNum")
        if type(invocation_num) is not int or invocation_num < 0:
            return {}

        if invocation_num == 0:
            text = str(payload.get("lastUserInput") or "").strip()
            command = text.splitlines()[0] if text else ""
            if _ENTER_CMD_RE.match(command) or _EXIT_CMD_RE.match(command):
                return _inject("当前为员工会话，禁止激活秘书模式。")

        if _is_subagent_conversation(conv_id, payload):
            return {}

        try:
            bind_res = mailbox.bind_coordinator_conversation(state_dir, emp_id, emp_gen, conv_id)
        except mailbox.MailboxError:
            return {}
        if not bind_res.get("isCoordinator"):
            return {}

        try:
            notify = mailbox.read_notify_seq(state_dir)
        except mailbox.MailboxError:
            return {}
        if not isinstance(notify, dict):
            return {}
        dirty = notify.get("dirtyTargets")
        if not isinstance(dirty, dict):
            return {}
        target_seq = dirty.get(emp_id, 0)
        if type(target_seq) is not int or target_seq <= 0:
            return {}

        try:
            wake_res = mailbox.wake_mailbox(
                state_dir,
                caller_env=os.environ,
                caller_cwd=cwd or None,
                conversation_id=conv_id,
            )
        except mailbox.MailboxError:
            return {}
        if wake_res.get("wake"):
            return _inject(_EMP_MAIL_WAKE_MSG)
        return {}

    if event == "Stop":
        if payload.get("terminationReason") != "NO_TOOL_CALL" or bool(payload.get("continuationActive")):
            return {}
        if _is_subagent_conversation(conv_id, payload):
            return {}
        try:
            bind_res = mailbox.bind_coordinator_conversation(state_dir, emp_id, emp_gen, conv_id)
        except mailbox.MailboxError:
            return {}
        if not bind_res.get("isCoordinator"):
            return {}

        try:
            wake_res = mailbox.wake_mailbox(
                state_dir,
                caller_env=os.environ,
                caller_cwd=cwd or None,
                conversation_id=conv_id,
            )
        except mailbox.MailboxError:
            return {}
        if wake_res.get("wake"):
            return {"decision": "continue", "reason": _EMP_STOP_MAIL_REASON}

        if payload.get("fullyIdle") is True and wake_res.get("endpointStatus") == "registered":
            try:
                watcher = mailbox.is_watcher_active(state_dir, emp_id)
            except mailbox.MailboxError:
                return {}
            if not watcher.get("active"):
                return {"decision": "continue", "reason": _EMP_STOP_WATCH_REASON}
        return {}

    return {}


def _secretary_state_dir(session: dict[str, Any]) -> str:
    root = _bound_root(session.get("workbenchRoot"))
    if root:
        return os.path.join(root, _SECRETARY_DIR)
    import state_store

    return state_store.resolve_default_state_dir()


def _check_secretary_mail(
    session: dict[str, Any], payload: dict[str, Any]
) -> tuple[str | None, bool]:
    import mailbox

    state_dir = _secretary_state_dir(session)
    try:
        notify = mailbox.read_notify_seq(state_dir)
    except mailbox.MailboxError:
        return None, False
    if not isinstance(notify, dict):
        return None, False
    dirty = notify.get("dirtyTargets")
    if not isinstance(dirty, dict):
        return None, False
    target_seq = dirty.get("secretary", 0)
    if type(target_seq) is not int or target_seq <= 0:
        return None, False
    last_seen = session.get("lastSeenMailSeq", 0)
    if type(last_seen) is not int or last_seen < 0:
        last_seen = 0
    if target_seq <= last_seen:
        return None, False

    cwd = str(payload.get("cwd") or "")
    conv_id = str(payload.get("conversationId") or "")
    try:
        wake_res = mailbox.wake_mailbox(
            state_dir,
            actor="secretary",
            caller_env=os.environ,
            caller_cwd=cwd or None,
            conversation_id=conv_id or None,
        )
    except mailbox.MailboxError:
        return None, False
    session["lastSeenMailSeq"] = target_seq
    if wake_res.get("wake"):
        return _SECRETARY_MAIL_WAKE_MSG, True
    return None, True


def _handle_pre_invocation(payload: dict[str, Any], session_path: str, now_ts: float) -> dict[str, Any]:
    invocation_num = payload.get("invocationNum")
    if type(invocation_num) is not int or invocation_num < 0:
        return {}

    if invocation_num > 0:
        session = _load_active_session(session_path, payload["conversationId"], entering=False)
        if session is None:
            return {}
        mail_msg, mail_dirty = _check_secretary_mail(session, payload)
        if mail_dirty:
            _save_session(session_path, session)
        if mail_msg:
            return _inject(mail_msg)
        return {}

    text = str(payload.get("lastUserInput") or "").strip()
    # Only the leading command line carries flags. Later lines are the user's task.
    command = text.splitlines()[0] if text else ""
    exiting = _EXIT_CMD_RE.match(command)
    enter = None if exiting else _ENTER_CMD_RE.match(command)
    session = _load_active_session(session_path, payload["conversationId"], entering=bool(enter))
    if session is None:
        if enter:
            return _inject("会话记录冲突或损坏，未进入秘书模式。停止启动，不执行简报或记录；请用户在新会话重试。")
        return {}

    if exiting:
        try:
            os.remove(session_path)
        except FileNotFoundError:
            pass
        return _inject("已退出秘书模式。此前的秘书身份和规则均已失效，秘书工具限制已解除。")

    prev_max = session["maxObservedSteps"]
    steps = payload.get("initialNumSteps")
    if type(steps) is not int or steps < 0:
        steps = prev_max
    session["maxObservedSteps"] = steps

    target = session["workbenchRoot"]
    if enter:
        target = _enter_target(enter.group(1) or "", str(payload.get("cwd") or ""))
    root = _bound_root(target)
    changed = root != session["workbenchRoot"]
    if changed:
        session["workbenchRoot"] = root
        session["injectedBuckets"] = {}
        session.pop("lastSeenMailSeq", None)

    message = _role_text(root)
    dirty = changed or steps != prev_max
    if enter:
        import shlex

        dirty = True
        if target:
            ctl = shlex.quote(os.path.join(_plugin_root(), "scripts", "secretaryctl.py"))
            message += f"\n本次进入先取一次简报：`python3 {ctl} brief --format markdown --workbench {shlex.quote(target)}`。"
        else:
            message += "\n工作台目标无效，停止启动，不执行简报；请用户指定有效的 --workbench 路径重新进入。"
    elif text.startswith("/compact") or steps < prev_max:
        message += "\n" + _build_reanchor_text(root)
    elif root:
        l1_msg, l1_dirty = _evaluate_urgent_l1(root, session, now_ts)
        dirty = dirty or l1_dirty
        if l1_msg:
            message += "\n" + l1_msg

    mail_msg, mail_dirty = _check_secretary_mail(session, payload)
    dirty = dirty or mail_dirty
    if mail_msg:
        message += "\n" + mail_msg

    if dirty:
        _save_session(session_path, session)
    return _inject(message)


def _handle_stop(payload: dict[str, Any], session_path: str) -> dict[str, Any]:
    if payload.get("terminationReason") != "NO_TOOL_CALL" or bool(payload.get("continuationActive")):
        return {}
    session = _load_active_session(session_path, payload["conversationId"])
    if session is None:
        return {}
    mail_msg, mail_dirty = _check_secretary_mail(session, payload)
    if mail_dirty:
        _save_session(session_path, session)
    if mail_msg:
        return {"decision": "continue", "reason": _SECRETARY_STOP_MAIL_REASON}
    return {}


def _handle_pre_tool_use(payload: dict[str, Any], session_path: str) -> dict[str, Any]:
    session = _load_active_session(session_path, payload["conversationId"])
    if session is None:
        return {"decision": "allow"}
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "")
    args = tool_call.get("args") or {}
    cwd = str(payload.get("cwd") or "")
    art_dir = str(payload.get("artifactDirectoryPath") or "").strip()
    wb_root = _bound_root(session["workbenchRoot"])

    if tool_name in ("write_file", "edit_file"):
        raw_path = str(args.get("Path") or args.get("path") or "")
        return _check_write_path(raw_path, cwd, wb_root, art_dir, session_path)
    if tool_name == "run_command":
        cmd = str(args.get("CommandLine") or args.get("commandLine") or "")
        return _check_run_command(cmd, cwd, wb_root, art_dir, session_path)
    if tool_name == "swarm":
        if args.get("action") == "add":
            return {
                "decision": "ask",
                "reason": "秘书模式下不得在本地会话派发 swarm worker 跨目录修改外部业务代码，请人工确认。",
            }
        return {"decision": "allow"}
    return {"decision": "allow"}


def dispatch_hook(payload: dict[str, Any], now_ts: float | None = None) -> dict[str, Any]:
    """Dispatch a single AGY lifecycle hook event and return strict camelCase output."""
    event = str(payload.get("hookEventName") or "")
    if event not in ("PreInvocation", "PreToolUse", "Stop"):
        return {}

    # Employee-side hard isolation: highest priority before any secretary session logic.
    if any(k in os.environ for k in _EMP_ENV_KEYS):
        return _handle_employee_hook(event, payload)

    conv_id = payload.get("conversationId")
    if not isinstance(conv_id, str) or not conv_id or conv_id != conv_id.strip() or not conv_id.isprintable():
        return {"decision": "allow"} if event == "PreToolUse" else {}

    session_path = _session_file_path(payload)
    if event == "PreToolUse":
        return _handle_pre_tool_use(payload, session_path)
    if event == "Stop":
        return _handle_stop(payload, session_path)

    import time

    ts = time.time() if now_ts is None else float(now_ts)
    return _handle_pre_invocation(payload, session_path, ts)


def main() -> int:
    raw = ""
    event = ""
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            raise ValueError("Hook stdin payload must be a JSON object")
        event = str(payload.get("hookEventName") or "")
        result = dispatch_hook(payload)
    except Exception as exc:  # noqa: BLE001
        print(f"[agy-secretary-hook] error ({event or 'unknown'}): {exc}", file=sys.stderr)
        if event == "PreToolUse" or '"PreToolUse"' in raw:
            result = {
                "decision": "ask",
                "reason": "agy-secretary hook 内部异常，请人工确认",
            }
        else:
            result = {}
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
