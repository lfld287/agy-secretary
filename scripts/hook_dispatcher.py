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

_ENTER_CMD_RE = re.compile(r"^/(?:secretary:)?secretary(?:\s+(.*))?$")
_EXIT_CMD_RE = re.compile(r"^/(?:secretary:)?secretary\s+(?:exit|off)(?:\s|$)")
_ENV_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

_FREE_WRITE_DIRS = frozenset({"inbox", "notes", "recipes"})
_SECRETARY_DIR = ".secretary"
_WORKBENCH_CONFIG = "workbench.json"
_LEDGER_FILE = "ledger.json"
_RENDERED_VIEWS = frozenset({"DASHBOARD.md", "TASKS.md", "EMPLOYEES.md"})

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


def _sanitize_id(raw: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]", "_", raw.strip())
    return cleaned or "default"


def _session_file_path(payload: dict[str, Any]) -> str:
    conv_id = _sanitize_id(str(payload.get("conversationId") or "default"))
    art_dir = str(payload.get("artifactDirectoryPath") or "").strip()
    if art_dir:
        return os.path.join(os.path.abspath(art_dir), "scratch", "secretary_session.json")
    plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    if not plugin_data:
        plugin_data = os.path.expanduser("~/.local/state/secretary")
    return os.path.join(os.path.abspath(plugin_data), "sessions", f"{conv_id}.json")


def _default_session(conv_id: str) -> dict[str, Any]:
    return {
        "schemaVersion": 2,
        "conversationId": conv_id,
        "workbenchRoot": None,
        "maxObservedSteps": 0,
        "injectedBuckets": {},
    }


def _load_active_session(path: str, conv_id: str) -> dict[str, Any] | None:
    import state_store

    data, _ = state_store.load_json_safe(path, lambda: _default_session(conv_id))
    if isinstance(data, dict) and data.get("state") == "INACTIVE":
        return None
    if not isinstance(data, dict) or data.get("conversationId") != conv_id:
        data = _default_session(conv_id)
    return data


def _save_session(path: str, session: dict[str, Any]) -> None:
    import state_store

    state_store.atomic_write_json(path, session)


def _system_step(text: str) -> dict[str, Any]:
    return {"systemMessage": {"systemMessage": text}}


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
        if len(parts) == 1 and rel not in ("archive", *_FREE_WRITE_DIRS):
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


def _parse_secretary_enter_args(raw_args: str, cwd: str) -> tuple[str | None, str | None]:
    """Parse optional '--workbench DIR' from /secretary args. Returns (wb_arg_real, raw_flag_value)."""
    import shlex

    if not raw_args:
        return (os.path.realpath(cwd) if cwd else None), None
    try:
        tokens = shlex.split(raw_args)
    except ValueError:
        tokens = raw_args.split()
    raw_wb: str | None = None
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok == "--workbench" and i + 1 < len(tokens):
            raw_wb = tokens[i + 1]
            i += 2
            continue
        if tok.startswith("--workbench="):
            raw_wb = tok.split("=", 1)[1]
            i += 1
            continue
        i += 1
    if raw_wb is not None:
        base = os.path.realpath(cwd) if cwd else os.getcwd()
        resolved = _resolve_safe_path(raw_wb, base)
        return os.path.realpath(resolved), resolved
    return (os.path.realpath(cwd) if cwd else None), None


def _build_reanchor_text(workbench_root: str | None) -> str:
    skill_path = os.path.join(_plugin_root(), "skills", "secretary", "SKILL.md")
    urgent_str = "无"
    emp_str = "无"
    wb_label = workbench_root or "(未绑定)"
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
        "<secretary_reanchor>\n"
        f"workbenchRoot: {wb_label}\n"
        f"SKILL.md: {skill_path}\n"
        "核心红线: 严禁直接修改 .secretary/ 或 DASHBOARD.md/TASKS.md/EMPLOYEES.md；"
        "严禁在外部业务仓写代码/执行构建单测/Git写操作；状态变更统一经 secretaryctl.py。\n"
        f"当前 urgent 事项: {urgent_str}\n"
        f"当前活跃员工: {emp_str}\n"
        "</secretary_reanchor>"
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


def _handle_pre_invocation(
    payload: dict[str, Any], session_path: str, session_exists: bool, now_ts: float
) -> dict[str, Any]:
    invocation_num = int(payload.get("invocationNum") or 0)
    if invocation_num != 0:
        return {}

    text = str(payload.get("lastUserInput") or "").strip()
    conv_id = str(payload.get("conversationId") or "default")

    # Zero-import INACTIVE fast path when session file does not exist
    session = _load_active_session(session_path, conv_id) if session_exists else None

    if session is None:
        if _EXIT_CMD_RE.match(text):
            return {}
        m = _ENTER_CMD_RE.match(text)
        if not m:
            return {}

        import shlex

        cwd = str(payload.get("cwd") or "").strip()
        target_dir, explicit_wb = _parse_secretary_enter_args(m.group(1) or "", cwd)
        wb_root: str | None = None
        if target_dir and os.path.isfile(os.path.join(target_dir, _SECRETARY_DIR, _WORKBENCH_CONFIG)):
            wb_root = target_dir

        session = _default_session(conv_id)
        session["workbenchRoot"] = wb_root
        session["maxObservedSteps"] = int(payload.get("initialNumSteps") or 0)
        _save_session(session_path, session)

        ctl = shlex.quote(os.path.join(_plugin_root(), "scripts", "secretaryctl.py"))
        wb_opt = f" --workbench {shlex.quote(explicit_wb)}" if explicit_wb else ""
        return {
            "injectSteps": [
                _system_step(
                    f"已进入秘书模式（ACTIVE，workbenchRoot: {wb_root or '无'}）。"
                    f"请先运行 `python3 {ctl} brief --format markdown{wb_opt}` 获取当前工作台简报与规则。"
                )
            ],
            "terminationBehavior": "",
        }

    # ACTIVE state
    if _EXIT_CMD_RE.match(text):
        try:
            os.remove(session_path)
        except FileNotFoundError:
            pass
        return {
            "injectSteps": [_system_step("已退出秘书模式，所有工具限制已解除。")],
            "terminationBehavior": "",
        }

    m = _ENTER_CMD_RE.match(text)
    if m:
        import shlex

        cwd = str(payload.get("cwd") or "").strip()
        target_dir, explicit_wb = _parse_secretary_enter_args(m.group(1) or "", cwd)
        if target_dir and os.path.isfile(os.path.join(target_dir, _SECRETARY_DIR, _WORKBENCH_CONFIG)):
            session["workbenchRoot"] = target_dir
            _save_session(session_path, session)
        ctl = shlex.quote(os.path.join(_plugin_root(), "scripts", "secretaryctl.py"))
        wb_opt = f" --workbench {shlex.quote(explicit_wb)}" if explicit_wb else ""
        return {
            "injectSteps": [
                _system_step(
                    f"秘书模式已处于 ACTIVE（workbenchRoot: {session.get('workbenchRoot') or '无'}）。"
                    f"请运行 `python3 {ctl} brief --format markdown{wb_opt}`。"
                )
            ],
            "terminationBehavior": "",
        }

    initial_steps = int(payload.get("initialNumSteps") or 0)
    prev_max = int(session.get("maxObservedSteps") or 0)
    wb_root = session.get("workbenchRoot")

    if text.startswith("/compact") or initial_steps < prev_max:
        session["maxObservedSteps"] = initial_steps
        _save_session(session_path, session)
        return {
            "injectSteps": [_system_step(_build_reanchor_text(wb_root))],
            "terminationBehavior": "",
        }

    dirty = False
    if initial_steps > prev_max:
        session["maxObservedSteps"] = initial_steps
        dirty = True

    if wb_root:
        l1_msg, l1_dirty = _evaluate_urgent_l1(wb_root, session, now_ts)
        dirty = dirty or l1_dirty
        if l1_msg:
            _save_session(session_path, session)
            return {
                "injectSteps": [_system_step(l1_msg)],
                "terminationBehavior": "",
            }

    if dirty:
        _save_session(session_path, session)
    return {}


def _handle_pre_tool_use(payload: dict[str, Any], session_path: str) -> dict[str, Any]:
    # Zero-import INACTIVE fast path
    if not os.path.exists(session_path):
        return {"decision": "allow"}

    conv_id = str(payload.get("conversationId") or "default")
    session = _load_active_session(session_path, conv_id)
    if session is None:
        return {"decision": "allow"}
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "")
    args = tool_call.get("args") or {}
    cwd = str(payload.get("cwd") or "")
    art_dir = str(payload.get("artifactDirectoryPath") or "").strip()
    wb_root = session.get("workbenchRoot")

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
    if event not in ("PreInvocation", "PreToolUse"):
        return {}

    session_path = _session_file_path(payload)
    if event == "PreToolUse":
        return _handle_pre_tool_use(payload, session_path)

    import time

    ts = time.time() if now_ts is None else float(now_ts)
    return _handle_pre_invocation(payload, session_path, os.path.exists(session_path), ts)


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
        print(f"[secretary-hook] error ({event or 'unknown'}): {exc}", file=sys.stderr)
        if event == "PreToolUse" or '"PreToolUse"' in raw:
            result = {
                "decision": "ask",
                "reason": "secretary hook 内部异常，请人工确认",
            }
        else:
            result = {}
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
