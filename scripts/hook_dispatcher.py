from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import sys
import time
from typing import Any

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_PLUGIN_ROOT = os.path.dirname(_SCRIPT_DIR)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import state_store  # noqa: E402
import workbench  # noqa: E402

VALID_STATES = frozenset({"INACTIVE", "ENTERING", "ACTIVE", "EXITING"})
ACTIVE_STATES = frozenset({"ENTERING", "ACTIVE", "EXITING"})

_ENTER_CMD_RE = re.compile(r"^/(?:secretary:)?secretary(?:\s+(.*))?$")
_EXIT_CMD_RE = re.compile(r"^/(?:secretary:)?secretary\s+(?:exit|off)(?:\s|$)")

_UNQUOTED_META_CHARS = frozenset({";", "&", "|", ">", "<", "`", "\n", "\r", "(", ")"})
_SECRETARYCTL_EXIT_RE = re.compile(r"\bsecretaryctl\.py\b.*\bsession\s+exit\b")

_FREE_WRITE_DIRS = frozenset({"inbox", "notes", "recipes"})
_FIND_DANGEROUS_FLAGS = frozenset(
    {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprintf", "-fprint0", "-fls"}
)
_SECRETARYCTL_VALUE_OPTS = frozenset(
    {
        "--title",
        "--brief",
        "--detail",
        "--summary",
        "--note",
        "--body",
        "--id",
        "--kind",
        "--priority",
        "--due",
        "--tags",
        "--status",
        "--snooze-until",
        "--file",
        "--dest",
        "--mode",
        "--scope",
        "--max-chars",
        "--pr-url",
        "--expected-fingerprint",
        "--thread-id",
        "--repo",
        "--pr",
        "--agent",
        "--worktree",
        "--branch",
        "--name",
        "--terminal",
        "--lines",
        "--orca",
        "--github",
        "--linear",
        "--pr-comments",
        "--archive-days",
        "--linear-team",
        "--linear-project",
    }
)

_TIER_B_PATTERNS = (
    re.compile(r"(?:^|[;&|\s])(?:python3?|node)\s+-[ce]\b"),
    re.compile(r"(?:^|[;&|\s])(?:ba)?sh\s+-c\b"),
    re.compile(r"(?:^|[;&|\s])eval(?:\s|$)"),
    re.compile(r"(?:^|[;&|\s])(?:sed|perl)\s+(?:[^\n]*\s)?-i(?:\S*)?(?:\s|$)"),
    re.compile(
        r"(?:^|[;&|\s(`])git\b(?:\s+-[A-Za-z]\s+\S+|\s+--[a-z-]+(?:=\S+)?)*"
        r"\s+(?:commit|push|checkout|reset|rebase|merge|apply|add|rm)\b"
    ),
    re.compile(r"(?:^|[;&|\s])(?:npm|pnpm|yarn|cargo|make)\s+"),
    re.compile(r"(?:^|[;&|\s])(?:go\s+(?:test|build)|pytest)(?:\s|$)"),
)

_READONLY_VIEW_CMDS = frozenset({"ls", "find", "head", "tail", "wc", "cat", "rg"})
_GH_READONLY_SUBS = frozenset({"list", "view", "status", "checks"})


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
        "schemaVersion": 1,
        "conversationId": conv_id,
        "state": "INACTIVE",
        "workbenchRoot": None,
        "maxObservedSteps": 0,
        "exitRequestedAt": None,
        "exitTidyDone": False,
        "lastNonUrgentAt": None,
        "injectedBuckets": {},
    }


def _load_session(payload: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    conv_id = str(payload.get("conversationId") or "default")
    path = _session_file_path(payload)
    data, _ = state_store.load_json_safe(path, lambda: _default_session(conv_id))
    if not isinstance(data, dict) or data.get("conversationId") != conv_id:
        data = _default_session(conv_id)
    if data.get("state") not in VALID_STATES:
        data["state"] = "INACTIVE"
    return path, data


def _save_session(path: str, session: dict[str, Any]) -> None:
    state_store.atomic_write_json(path, session)


def _system_step(text: str, user_markdown: str | None = None) -> dict[str, Any]:
    inner: dict[str, Any] = {"systemMessage": text}
    if user_markdown is not None:
        inner["metadata"] = {"user_markdown": user_markdown}
    return {"systemMessage": inner}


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


def _check_write_path(raw_path: str, cwd: str, workbench_root: str) -> dict[str, str]:
    if not raw_path or not isinstance(raw_path, str):
        return {"decision": "deny", "reason": "缺少目标文件路径，秘书模式下拒绝写入。"}
    wb_real = os.path.realpath(workbench_root)
    base_dir = os.path.realpath(cwd) if cwd else wb_real
    try:
        resolved = _resolve_safe_path(raw_path, base_dir)
    except ValueError as exc:
        return {"decision": "deny", "reason": f"路径解析失败，拒绝写入：{exc}"}
    if not _is_within_dir(resolved, wb_real) or resolved == wb_real:
        return {
            "decision": "deny",
            "reason": f"秘书模式禁止向工作台之外写入文件：{raw_path}（工作台：{wb_real}）。",
        }
    rel = os.path.relpath(resolved, wb_real)
    parts = rel.split(os.sep)
    if parts[0] == workbench.SECRETARY_DIR:
        return {
            "decision": "deny",
            "reason": "禁止直接修改 .secretary/ 内部状态文件，请通过 secretaryctl.py 操作。",
        }
    if rel in workbench.RENDERED_VIEWS:
        return {
            "decision": "deny",
            "reason": f"禁止直接编辑渲染视图 {rel}，请通过 secretaryctl.py 更新账本后由 tidy 自动渲染。",
        }
    if parts[0] not in _FREE_WRITE_DIRS or len(parts) < 2:
        return {
            "decision": "deny",
            "reason": f"秘书模式仅允许在工作台 inbox/、notes/、recipes/ 目录内自由写作，拒绝写入：{rel}。",
        }
    return {"decision": "allow"}


def _has_unquoted_shell_meta(cmd: str) -> bool:
    """Return True if cmd has unquoted shell metacharacters, unclosed quotes, or command substitution."""
    in_single = False
    in_double = False
    i = 0
    n = len(cmd)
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
            if ch == "`" or (ch == "$" and i + 1 < n and cmd[i + 1] == "("):
                return True
            i += 1
            continue
        if ch == "\\" and i + 1 < n:
            i += 2
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            i += 1
            continue
        if ch in _UNQUOTED_META_CHARS or (ch == "$" and i + 1 < n and cmd[i + 1] == "("):
            return True
        i += 1
    return in_single or in_double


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


def _extract_workbench_args(tokens: list[str]) -> tuple[list[str], bool]:
    vals: list[str] = []
    i = 2
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok == "--":
            break
        if tok == "--workbench":
            if i + 1 >= n:
                return vals, False
            vals.append(tokens[i + 1])
            i += 2
            continue
        if tok.startswith("--workbench="):
            vals.append(tok.split("=", 1)[1])
            i += 1
            continue
        if tok in _SECRETARYCTL_VALUE_OPTS:
            i += 2
            continue
        i += 1
    return vals, True


def _secretaryctl_workbench_matches(
    tokens: list[str],
    cwd: str,
    wb_real: str,
    *,
    require_cwd_match_if_absent: bool = False,
) -> bool:
    vals, valid = _extract_workbench_args(tokens)
    if not valid:
        return False
    base_dir = os.path.realpath(cwd) if cwd else wb_real
    if not vals:
        if require_cwd_match_if_absent and cwd:
            return os.path.realpath(cwd) == wb_real
        return True
    for raw_wb in vals:
        try:
            resolved = _resolve_safe_path(raw_wb, base_dir)
        except ValueError:
            return False
        if resolved != wb_real:
            return False
    return True


def _check_session_exit_precondition(
    wb_real: str, session: dict[str, Any]
) -> dict[str, str] | None:
    if not wb_real:
        return None
    ledger_path = os.path.join(wb_real, workbench.SECRETARY_DIR, workbench.LEDGER_FILE)
    ledger, _ = state_store.load_json_safe(ledger_path, dict)
    last_tidy_mode = ledger.get("lastTidyMode")
    last_tidy = state_store.parse_iso_ts(ledger.get("lastTidyAt"))
    if last_tidy_mode != "exit" or last_tidy is None:
        return {
            "decision": "deny",
            "reason": "退出秘书模式前须先执行 tidy --mode exit 完成整理（lastTidyMode 非 exit）。",
        }
    exit_req = state_store.parse_iso_ts(session.get("exitRequestedAt"))
    if exit_req is not None and not (session.get("exitTidyDone") or last_tidy >= exit_req):
        return {
            "decision": "deny",
            "reason": "退出秘书模式前须先执行 tidy --mode exit 完成整理（lastTidyAt 早于退出请求时间）。",
        }
    return None


def _is_readonly_gh(tokens: list[str]) -> bool:
    return (
        len(tokens) >= 3
        and tokens[0] == "gh"
        and tokens[1] in ("pr", "issue")
        and tokens[2] in _GH_READONLY_SUBS
    )


def _is_allowed_orca(tokens: list[str]) -> bool:
    if len(tokens) < 2 or tokens[0] != "orca":
        return False
    sub = tokens[1]
    if sub == "status":
        return True
    if len(tokens) >= 3:
        pair = (sub, tokens[2])
        if pair in (
            ("repo", "list"),
            ("worktree", "list"),
            ("worktree", "ps"),
            ("agent", "list"),
            ("terminal", "list"),
            ("terminal", "read"),
            ("terminal", "send"),
            ("orchestration", "status"),
            ("orchestration", "worker-read"),
            ("skills", "get"),
        ):
            return True
    return False


def _is_workbench_readonly_view(tokens: list[str], cwd: str, workbench_root: str) -> bool:
    if not tokens or tokens[0] not in _READONLY_VIEW_CMDS:
        return False
    wb_real = os.path.realpath(workbench_root)
    base_dir = os.path.realpath(cwd) if cwd else wb_real
    if not _is_within_dir(base_dir, wb_real):
        return False
    if tokens[0] == "find":
        for tok in tokens[1:]:
            if tok in _FIND_DANGEROUS_FLAGS:
                return False
    elif tokens[0] == "rg":
        for tok in tokens[1:]:
            if tok in ("--pre", "--pre-glob") or tok.startswith(("--pre=", "--pre-glob=")):
                return False
    after_double_dash = False
    for tok in tokens[1:]:
        if not after_double_dash and tok == "--":
            after_double_dash = True
            continue
        if not after_double_dash and tok.startswith("-"):
            continue
        try:
            resolved = _resolve_safe_path(tok, base_dir)
        except ValueError:
            return False
        if not _is_within_dir(resolved, wb_real):
            return False
    return True


def _check_run_command(cmd: str, cwd: str, session: dict[str, Any]) -> dict[str, str]:
    wb_root = str(session.get("workbenchRoot") or cwd or "")
    wb_real = os.path.realpath(wb_root) if wb_root else ""

    has_meta = _has_unquoted_shell_meta(cmd)
    tokens: list[str] = []
    if not has_meta:
        try:
            tokens = shlex.split(cmd)
        except ValueError:
            tokens = []

    if tokens and _looks_like_secretaryctl_cmd(tokens):
        if not _is_secretaryctl_cmd(tokens, cwd):
            return {
                "decision": "deny",
                "reason": "拒绝执行非本插件真实路径的 secretaryctl.py 脚本。",
            }
        if wb_real and not _secretaryctl_workbench_matches(tokens, cwd, wb_real):
            return {
                "decision": "deny",
                "reason": f"secretaryctl.py 的 --workbench 参数与当前锁定工作台（{wb_real}）不一致，拒绝执行。",
            }
        if len(tokens) >= 4 and tokens[2] == "session" and tokens[3] == "exit":
            exit_gate = _check_session_exit_precondition(wb_real, session)
            if exit_gate is not None:
                return exit_gate
        return {"decision": "allow"}

    if _SECRETARYCTL_EXIT_RE.search(cmd):
        exit_gate = _check_session_exit_precondition(wb_real, session)
        if exit_gate is not None:
            return exit_gate

    if tokens and _is_allowed_orca(tokens):
        return {"decision": "allow"}

    for pat in _TIER_B_PATTERNS:
        if pat.search(cmd):
            return {
                "decision": "deny",
                "reason": "秘书模式下硬拦截危险/写仓库/构建测试命令（Tier B）。",
            }

    if tokens and (
        _is_readonly_gh(tokens)
        or _is_workbench_readonly_view(tokens, cwd, wb_root)
    ):
        return {"decision": "allow"}

    return {
        "decision": "ask",
        "reason": "命令不在秘书模式白名单内或包含 shell 元字符，请人工确认。",
    }


def _handle_session_start(payload: dict[str, Any], session: dict[str, Any]) -> dict[str, Any]:
    if session.get("state") != "INACTIVE":
        return {}
    cwd = str(payload.get("cwd") or "").strip()
    if not cwd:
        return {}
    cfg_path = os.path.join(os.path.abspath(cwd), workbench.SECRETARY_DIR, workbench.WORKBENCH_CONFIG)
    if not os.path.isfile(cfg_path):
        return {}
    return {
        "injectSteps": [
            _system_step(
                "当前目录存在秘书工作台（.secretary/workbench.json）。保持普通对话模式；如需进入秘书模式，请提示用户输入 /secretary。",
                user_markdown="检测到秘书工作台，输入 `/secretary` 可进入秘书模式。",
            )
        ]
    }


def _build_reanchor_text(workbench_root: str) -> str:
    skill_path = os.path.join(_plugin_root(), "skills", "secretary", "SKILL.md")
    ledger_path = os.path.join(workbench_root, workbench.SECRETARY_DIR, workbench.LEDGER_FILE)
    ledger, _ = state_store.load_json_safe(ledger_path, dict)
    urgent_items = [
        it for it in (ledger.get("items") or [])
        if it.get("status") not in workbench.ITEM_TERMINAL_STATUSES and it.get("priority") == "urgent"
    ]
    active_emps = [
        e for e in (ledger.get("employees") or [])
        if e.get("status") not in workbench.EMPLOYEE_TERMINAL_STATUSES
    ]
    urgent_str = ", ".join(f"{it.get('id')}:{it.get('title')}" for it in urgent_items[:5]) or "无"
    emp_str = ", ".join(f"{e.get('id')}:{e.get('status')}" for e in active_emps[:5]) or "无"
    return (
        "<secretary_reanchor>\n"
        f"workbenchRoot: {workbench_root}\n"
        f"SKILL.md: {skill_path}\n"
        "核心红线: 严禁直接修改 .secretary/ 或 DASHBOARD.md/TASKS.md/EMPLOYEES.md；"
        "严禁在外部业务仓写代码/执行构建单测/Git写操作；状态变更统一经 secretaryctl.py。\n"
        f"当前 urgent 事项: {urgent_str}\n"
        f"当前活跃员工: {emp_str}\n"
        "</secretary_reanchor>"
    )


def _evaluate_l1_gating(
    workbench_root: str, session: dict[str, Any], now_ts: float
) -> tuple[str | None, bool]:
    sec_dir = os.path.join(workbench_root, workbench.SECRETARY_DIR)
    cfg, _ = state_store.load_json_safe(
        os.path.join(sec_dir, workbench.WORKBENCH_CONFIG), workbench.default_workbench_config
    )
    ledger, _ = state_store.load_json_safe(os.path.join(sec_dir, workbench.LEDGER_FILE), dict)
    radar, _ = state_store.load_json_safe(os.path.join(sec_dir, workbench.RADAR_CACHE_FILE), dict)
    inbox_files = workbench._list_inbox_files(workbench_root)

    cooldowns = cfg.get("cooldowns") or {}
    urgent_cd = int(cooldowns.get("urgentReminderMinutes", 60)) * 60
    radar_stale_sec = int(cooldowns.get("radarStaleMinutes", 30)) * 60
    tidy_stale_sec = int(cooldowns.get("tidyStaleMinutes", 240)) * 60
    inbox_thresh = int(cooldowns.get("inboxBacklogThreshold", 5))
    non_urgent_gap = int(cooldowns.get("nonUrgentGapMinutes", 15)) * 60

    buckets: dict[str, Any] = session.setdefault("injectedBuckets", {})
    now_iso = state_store.utc_now_iso(now_ts)
    notes: list[str] = []
    dirty = False

    def _bucket_due(key: str, sig: str, cd_sec: int) -> bool:
        prev = buckets.get(key)
        if isinstance(prev, dict):
            prev_ts = state_store.parse_iso_ts(prev.get("ts"))
            if prev.get("hash") == sig and prev_ts is not None and (now_ts - prev_ts) < cd_sec:
                return False
        return True

    # 1. Urgent due items
    due_items = [
        it for it in workbench._find_due_reminders(ledger.get("items") or [], now_ts)
        if it.get("priority") == "urgent"
    ]
    if due_items:
        sig = hashlib.sha1(
            "|".join(f"{it.get('id')}:{it.get('dueAt') or it.get('snoozeUntil')}" for it in due_items).encode()
        ).hexdigest()[:12]
        if _bucket_due("urgent_due", sig, urgent_cd):
            titles = "、".join(f"[{it.get('id')}] {it.get('title')}" for it in due_items[:3])
            notes.append(f"紧急到期提醒：{titles}")
            buckets["urgent_due"] = {"hash": sig, "ts": now_iso}
            dirty = True
    elif "urgent_due" in buckets:
        del buckets["urgent_due"]
        dirty = True

    last_non_urgent = state_store.parse_iso_ts(session.get("lastNonUrgentAt"))
    non_urgent_allowed = last_non_urgent is None or (now_ts - last_non_urgent) >= non_urgent_gap
    non_urgent_fired = False

    # 2. External radar staleness
    caps = cfg.get("capabilities") or {}
    ext_enabled = any(bool(caps.get(k)) for k in ("orca", "github", "linear", "prComments"))
    radar_ts = state_store.parse_iso_ts(
        radar.get("updatedAt") or radar.get("fetchedAt") or radar.get("syncedAt") or radar.get("generatedAt")
    )
    if ext_enabled and (radar_ts is None or (now_ts - radar_ts) > radar_stale_sec):
        sig = hashlib.sha1(f"radar:{radar_ts}".encode()).hexdigest()[:12]
        if non_urgent_allowed and _bucket_due("radar_stale", sig, radar_stale_sec):
            notes.append("外部雷达缓存已陈旧（>30m），可按需同步")
            buckets["radar_stale"] = {"hash": sig, "ts": now_iso}
            non_urgent_fired = True
            dirty = True
    elif "radar_stale" in buckets:
        del buckets["radar_stale"]
        dirty = True

    # 3. Tidy backlog
    last_tidy_ts = state_store.parse_iso_ts(ledger.get("lastTidyAt"))
    tidy_stale = last_tidy_ts is None or (now_ts - last_tidy_ts) > tidy_stale_sec
    inbox_backlog = len(inbox_files) >= inbox_thresh
    if tidy_stale or inbox_backlog:
        sig = hashlib.sha1(f"tidy:{last_tidy_ts}:{len(inbox_files)}".encode()).hexdigest()[:12]
        if non_urgent_allowed and _bucket_due("tidy_backlog", sig, 120 * 60):
            notes.append(f"工作台待整理（inbox={len(inbox_files)} 项）")
            buckets["tidy_backlog"] = {"hash": sig, "ts": now_iso}
            non_urgent_fired = True
            dirty = True
    elif "tidy_backlog" in buckets:
        del buckets["tidy_backlog"]
        dirty = True

    if non_urgent_fired:
        session["lastNonUrgentAt"] = now_iso
        dirty = True

    if not notes:
        return None, dirty
    msg = (
        "【秘书 L1 轻量提醒】请在回答用户当前问题后，于文末附注 1–2 行，勿打断当前主题："
        + "；".join(notes)
    )
    return msg, dirty


def _handle_pre_invocation(
    payload: dict[str, Any], session_path: str, session: dict[str, Any], now_ts: float
) -> dict[str, Any]:
    if int(payload.get("invocationNum") or 0) != 0:
        return {}

    text = str(payload.get("lastUserInput") or "").strip()
    cwd = str(payload.get("cwd") or "").strip()
    state = session.get("state", "INACTIVE")

    if state == "INACTIVE":
        if _EXIT_CMD_RE.match(text):
            return {}
        m = _ENTER_CMD_RE.match(text)
        if not m:
            return {}
        allow_force = "--force" in (m.group(1) or "").split()
        check = workbench.validate_workbench_dir(cwd, allow_force=allow_force)
        if not check["ok"]:
            return {
                "injectSteps": [
                    _system_step(
                        f"无法激活秘书模式（{check['code']}）：{check['reason']}。请切换到专用工作台目录，或显式使用 `/secretary --force`。"
                    )
                ],
                "terminationBehavior": "",
            }
        wb_real = os.path.realpath(cwd)
        session["state"] = "ENTERING"
        session["workbenchRoot"] = wb_real
        session["exitRequestedAt"] = None
        session["exitTidyDone"] = False
        _save_session(session_path, session)
        ctl = shlex.quote(os.path.join(_plugin_root(), "scripts", "secretaryctl.py"))
        q_wb = shlex.quote(wb_real)
        force_flag = " --force" if allow_force else ""
        return {
            "injectSteps": [
                _system_step(
                    f"已锁定秘书工作台 {wb_real}（状态 ENTERING）。请依次执行：\n"
                    f"1. `python3 {ctl} session enter --workbench {q_wb}{force_flag}`\n"
                    f"2. 按需同步外部雷达\n"
                    f"3. `python3 {ctl} tidy --workbench {q_wb} --mode enter`"
                )
            ],
            "terminationBehavior": "",
        }

    # Active states: ENTERING | ACTIVE | EXITING
    initial_steps = int(payload.get("initialNumSteps") or 0)
    prev_max = int(session.get("maxObservedSteps") or 0)
    wb_root = str(session.get("workbenchRoot") or cwd)

    if _EXIT_CMD_RE.match(text):
        session["state"] = "EXITING"
        session["exitRequestedAt"] = state_store.utc_now_iso(now_ts)
        session["exitTidyDone"] = False
        session["maxObservedSteps"] = initial_steps
        _save_session(session_path, session)
        ctl = shlex.quote(os.path.join(_plugin_root(), "scripts", "secretaryctl.py"))
        q_wb = shlex.quote(os.path.realpath(wb_root))
        return {
            "injectSteps": [
                _system_step(
                    f"收到退出秘书模式请求（EXITING）。请先执行 `python3 {ctl} tidy --workbench {q_wb} --mode exit` 完成归档整理并取消活跃 `schedule`，再调用 `python3 {ctl} session exit --workbench {q_wb}`。"
                )
            ],
            "terminationBehavior": "",
        }

    is_compact = text.startswith("/compact") or initial_steps < prev_max
    if is_compact:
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

    if state == "ACTIVE" and wb_root:
        l1_msg, l1_dirty = _evaluate_l1_gating(wb_root, session, now_ts)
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


def _handle_pre_tool_use(payload: dict[str, Any], session: dict[str, Any]) -> dict[str, Any]:
    if session.get("state") == "INACTIVE":
        return {"decision": "allow"}
    tool_call = payload.get("toolCall") or {}
    tool_name = str(tool_call.get("name") or "")
    args = tool_call.get("args") or {}
    cwd = str(payload.get("cwd") or "")
    wb_root = str(session.get("workbenchRoot") or cwd)

    if tool_name in ("write_file", "edit_file"):
        raw_path = str(args.get("Path") or args.get("path") or "")
        return _check_write_path(raw_path, cwd, wb_root)
    if tool_name == "run_command":
        cmd = str(args.get("CommandLine") or args.get("commandLine") or "")
        return _check_run_command(cmd, cwd, session)
    if tool_name == "swarm":
        if args.get("action") == "add":
            return {
                "decision": "ask",
                "reason": "秘书模式下不得在本地会话派发 swarm worker 跨目录修改外部业务代码，请人工确认。",
            }
        return {"decision": "allow"}
    return {"decision": "allow"}


def _handle_post_tool_use(
    payload: dict[str, Any], session_path: str, session: dict[str, Any]
) -> dict[str, Any]:
    if session.get("state") == "INACTIVE" or payload.get("error"):
        return {}
    tool_call = payload.get("toolCall") or {}
    if tool_call.get("name") != "run_command":
        return {}
    args = tool_call.get("args") or {}
    cmd = str(args.get("CommandLine") or args.get("commandLine") or "")
    if _has_unquoted_shell_meta(cmd):
        return {}
    try:
        tokens = shlex.split(cmd)
    except ValueError:
        return {}
    cwd = str(payload.get("cwd") or "")
    wb_root = str(session.get("workbenchRoot") or cwd)
    wb_real = os.path.realpath(wb_root) if wb_root else ""
    if not _is_secretaryctl_cmd(tokens, cwd) or len(tokens) < 3:
        return {}
    if wb_real and not _secretaryctl_workbench_matches(
        tokens, cwd, wb_real, require_cwd_match_if_absent=True
    ):
        return {}

    sub = tokens[2]
    rest = tokens[3:]
    changed = False

    if sub == "session" and rest[:1] == ["enter"]:
        session["state"] = "ENTERING"
        if wb_real:
            session["workbenchRoot"] = wb_real
        session["exitRequestedAt"] = None
        session["exitTidyDone"] = False
        changed = True
    elif sub == "tidy":
        mode = None
        for idx, tok in enumerate(rest):
            if tok == "--mode" and idx + 1 < len(rest):
                mode = rest[idx + 1]
            elif tok.startswith("--mode="):
                mode = tok.split("=", 1)[1]
        if mode == "enter":
            session["state"] = "ACTIVE"
            changed = True
        elif mode == "exit":
            session["state"] = "EXITING"
            session["exitTidyDone"] = True
            changed = True
    elif sub == "session" and rest[:1] == ["exit"]:
        session["state"] = "INACTIVE"
        session["workbenchRoot"] = None
        session["exitRequestedAt"] = None
        session["exitTidyDone"] = False
        session["lastNonUrgentAt"] = None
        session["injectedBuckets"] = {}
        changed = True

    if changed:
        _save_session(session_path, session)
    return {}


def _handle_stop(payload: dict[str, Any], session: dict[str, Any]) -> dict[str, Any]:
    if (
        session.get("state") == "EXITING"
        and not payload.get("continuationActive", False)
    ):
        wb_root = str(session.get("workbenchRoot") or payload.get("cwd") or "")
        ctl = shlex.quote(os.path.join(_plugin_root(), "scripts", "secretaryctl.py"))
        wb_opt = f" --workbench {shlex.quote(os.path.realpath(wb_root))}" if wb_root else ""
        if not session.get("exitTidyDone"):
            reason = (
                f"退出秘书模式前须先执行 `python3 {ctl} tidy{wb_opt} --mode exit` 完成整理归档、取消后台 schedule，"
                f"再调用 `python3 {ctl} session exit{wb_opt}`。"
            )
        else:
            reason = (
                f"退出整理已完成，请取消后台 schedule（如有）并调用 `python3 {ctl} session exit{wb_opt}` 完成退出。"
            )
        return {
            "decision": "continue",
            "reason": reason,
        }
    return {}


def dispatch_hook(payload: dict[str, Any], now_ts: float | None = None) -> dict[str, Any]:
    """Dispatch a single AGY lifecycle hook event and return strict camelCase output."""
    event = str(payload.get("hookEventName") or "")
    ts = time.time() if now_ts is None else float(now_ts)
    session_path, session = _load_session(payload)

    if event == "SessionStart":
        return _handle_session_start(payload, session)
    if event == "PreInvocation":
        return _handle_pre_invocation(payload, session_path, session, ts)
    if event == "PreToolUse":
        return _handle_pre_tool_use(payload, session)
    if event == "PostToolUse":
        return _handle_post_tool_use(payload, session_path, session)
    if event == "Stop":
        return _handle_stop(payload, session)
    return {}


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
