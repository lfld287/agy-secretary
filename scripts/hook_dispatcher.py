"""Minimal two-event (PreInvocation + Stop) hook dispatcher for agy-secretary."""
from __future__ import annotations

import json
import os
import sys

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_PLUGIN_ROOT = os.path.dirname(_SCRIPT_DIR)
_CTL_PATH = os.path.join(_SCRIPT_DIR, "secretaryctl.py")
_SKILL_PATH = os.path.join(_PLUGIN_ROOT, "skills", "secretary", "SKILL.md")
_TIDY_DOC_PATH = os.path.join(_PLUGIN_ROOT, "skills", "secretary", "references", "tidy.md")

_EMP_ENV_KEYS = ("AGY_SECRETARY_ROOT", "AGY_SECRETARY_ID", "AGY_SECRETARY_GENERATION")
_CMD_PREFIXES = ("/secretary", "/agy-secretary:secretary")


def _ctl_cmd(args: str = "") -> str:
    import shlex
    q = shlex.quote(_CTL_PATH)
    return f"python3 -B {q} {args}" if args else f"python3 -B {q}"


def _inject(message: str) -> dict[str, Any]:
    return {"injectSteps": [{"systemMessage": {"systemMessage": message}}]}


def _is_top_level(p: dict[str, Any]) -> bool:
    cid, rid = p.get("conversationId"), p.get("rootConversationId")
    return isinstance(cid, str) and isinstance(rid, str) and bool(cid.strip()) and cid == cid.strip() and "\0" not in cid and cid == rid


def _parse_secretary_cmd(p: dict[str, Any]) -> str | None:
    inv = p.get("invocationNum")
    if p.get("hookEventName") != "PreInvocation" or (inv is not None and not (type(inv) is int and inv == 0)):
        return None
    text = p["lastUserInput"].strip() if isinstance(p.get("lastUserInput"), str) else ""
    first = text.splitlines()[0].strip() if text else ""
    for prefix in _CMD_PREFIXES:
        if first == prefix:
            return ""
        if first.startswith(prefix) and first[len(prefix)].isspace():
            rest = first[len(prefix):].strip()
            return rest.split()[0].lower() if rest else ""
    return None


def _not_continuing(p: dict[str, Any]) -> bool:
    val = p.get("continuationActive")
    return val is None or val is False


def _step_count(p: dict[str, Any]) -> int | None:
    for key in ("stepCount", "initialNumSteps"):
        if type(p.get(key)) is int and p[key] >= 0:
            return p[key]
    return None


def _session_file_path(p: dict[str, Any], filename: str = "secretary_session.json") -> str | None:
    art = p.get("artifactDirectoryPath")
    return os.path.join(art, "scratch", filename) if isinstance(art, str) and os.path.isabs(art) and "\0" not in art else None


def _read_session_map(session_path: str | None) -> dict[str, Any]:
    if not session_path or not os.path.isfile(session_path):
        return {}
    try:
        with open(session_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_json_atomic(path: str, data: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)


def _load_local_session(session_path: str | None, conv_id: str) -> dict[str, Any] | None:
    entry = _read_session_map(session_path).get(conv_id)
    if not isinstance(entry, dict):
        return None
    wb_root, max_steps = entry.get("workbenchRoot"), entry.get("maxObservedSteps", 0)
    if not isinstance(wb_root, str) or not os.path.isabs(wb_root) or "\0" in wb_root:
        return None
    return {
        "workbenchRoot": wb_root,
        "maxObservedSteps": max_steps if type(max_steps) is int and max_steps >= 0 else 0,
        "pausing": entry.get("pausing") is True,
        "resuming": entry.get("resuming") is True,
    }


def _session_entry(
    wb_root: str, max_steps: int, pausing: bool = False, resuming: bool = False
) -> dict[str, Any]:
    entry: dict[str, Any] = {"workbenchRoot": wb_root, "maxObservedSteps": max_steps}
    if pausing:
        entry["pausing"] = True
    if resuming:
        entry["resuming"] = True
    return entry


def _update_local_session(session_path: str | None, conv_id: str, entry: dict[str, Any] | None) -> bool:
    if not session_path:
        return False
    try:
        data = _read_session_map(session_path)
        if entry is None:
            if conv_id not in data:
                return True
            del data[conv_id]
            if not data:
                os.unlink(session_path)
                return True
        else:
            data[conv_id] = entry
        _write_json_atomic(session_path, data)
        return True
    except OSError:
        return False


def _safe_display_path(value: str) -> str:
    import re

    out = re.sub(
        r"\[/?AGY_SECRETARY(?:_EMPLOYEE)?_BOOTSTRAP\]|</?agy-secretary(?:-skill)?>",
        lambda m: f"{m.group(0)[:-1]}:escaped{m.group(0)[-1]}",
        value,
        flags=re.IGNORECASE,
    )
    escaped: list[str] = []
    for ch in out:
        code = ord(ch)
        if ch == "\n":
            escaped.append("\\n")
        elif ch == "\r":
            escaped.append("\\r")
        elif ch == "\t":
            escaped.append("\\t")
        elif code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F:
            escaped.append(f"\\x{code:02x}")
        elif code in (0x2028, 0x2029):
            escaped.append(f"\\u{code:04x}")
        else:
            escaped.append(ch)
    return "".join(escaped)


def _format_workbench_error(exc: ValueError) -> str:
    import re

    match = re.fullmatch(
        r"(?:Unsupported (?:workbench|ledger)\.json schema version|Invalid ledger version): found (\d+), expected (\d+)",
        str(exc),
    )
    if match:
        return f"[agy-secretary] 工作台版本不兼容（found {match.group(1)}, expected {match.group(2)}），已拒绝加载。"
    return "[agy-secretary] 工作台配置或账本不合法，已拒绝加载。"


def _identity_block(wb_root: str) -> str:
    safe_root = _safe_display_path(wb_root)
    return (
        f"<agy-secretary>\n你当前处于私人秘书模式（工作台：{safe_root}）。\n"
        f"请遵循技能文档 {_SKILL_PATH}，并通过 `{_ctl_cmd()}` 操作工作台与员工信箱。\n</agy-secretary>"
    )


def _load_modules() -> tuple[Any, Any, Any]:
    if _SCRIPT_DIR not in sys.path:
        sys.path.insert(0, _SCRIPT_DIR)
    import employees, letters, workbench as wb  # noqa: E401
    return wb, employees, letters


def _load_bootstrap() -> Any:
    if _SCRIPT_DIR not in sys.path:
        sys.path.insert(0, _SCRIPT_DIR)
    import bootstrap  # noqa: E401
    return bootstrap


def _handle_employee(event: str, payload: dict[str, Any], env: dict[str, str]) -> dict[str, Any]:
    wb, employees, letters = _load_modules()
    if not wb.check_env_is_employee(env):
        return {}
    conv_id, cwd = payload["conversationId"], payload.get("cwd")
    if not isinstance(cwd, str) or not os.path.isabs(cwd):
        return {}
    try:
        caller = letters.detect_caller_env(env)
        if caller.get("role") != "employee":
            return {}
        root, emp_id, gen = caller["root"], caller["id"], caller["generation"]
        if event == "PreInvocation":
            res = letters.bind_and_wake(root, emp_id, gen, cwd, conv_id)
            steps = _step_count(payload)
            emp_session_path = _session_file_path(payload, "employee_session.json")
            prev_entry = _read_session_map(emp_session_path).get(conv_id) if emp_session_path else None
            prev_max = (
                prev_entry.get("maxObservedSteps")
                if isinstance(prev_entry, dict)
                and type(prev_entry.get("maxObservedSteps")) is int
                and prev_entry.get("maxObservedSteps") >= 0
                else None
            )
            compacted = prev_max is not None and steps is not None and steps < prev_max
            if emp_session_path and steps is not None and (prev_max is None or compacted or steps > prev_max):
                _update_local_session(emp_session_path, conv_id, {"maxObservedSteps": steps})

            parts: list[str] = []
            if res.get("bound") or compacted:
                bootstrap = _load_bootstrap()
                trigger = "compaction" if compacted else "bind"
                boot_block = bootstrap.render_employee_bootstrap(_PLUGIN_ROOT, _ctl_cmd(), trigger=trigger)
                if boot_block:
                    parts.append(boot_block)
            if res.get("wake"):
                n = int(res.get("count", 1))
                parts.append(
                    f"[agy-secretary] 信箱有 {n} 封待领新信件，请运行 `{_ctl_cmd('mail claim')}` 查看并处理；"
                    f"领信后若无活跃监听，请立即后台挂起 `{_ctl_cmd('mail watch')}` 保持任务期可随时唤醒。"
                )
            return _inject("\n\n".join(parts)) if parts else {}
        if event == "Stop" and payload.get("terminationReason") == "NO_TOOL_CALL" and _not_continuing(payload):
            state = wb.load(root)
            letters.verify_employee(root, state, caller, cwd=cwd, conversation_id=conv_id)
            if letters.pending_messages(state, emp_id, generation=gen):
                return {
                    "decision": "continue",
                    "reason": (
                        f"信箱仍有未领取的新信件，请先运行 `{_ctl_cmd('mail claim')}` 查看并处理；"
                        f"领信后若无活跃监听，请立即后台挂起 `{_ctl_cmd('mail watch')}` 保持任务期可随时唤醒。"
                    ),
                }
            if not wb.is_watcher_active(root, emp_id, gen):
                return {
                    "decision": "continue",
                    "reason": (
                        "挂起等待 subagent / Swarm 成员或空闲等信前，请先使用 "
                        "run_command(WaitMsBeforeAsync=500, IsDaemon=false) 运行 "
                        f"`{_ctl_cmd('mail watch')}` 挂起一次性信箱监听，确保任务期间与空闲时都能被秘书零敲键唤醒。"
                    ),
                }
    except (OSError, PermissionError, ValueError):
        return {}
    return {}


def _safe_probe(wb: Any, path: str) -> str:
    try:
        return wb.probe(path) if os.path.isabs(path) else "missing"
    except ValueError:
        return "missing"


def _safe_inspect_status(wb: Any, path: str) -> tuple[str, dict[str, Any] | None]:
    if not os.path.isabs(path):
        return "missing", None
    try:
        with wb.inspect_desk(path) as (status, _, _, state):
            return status, state
    except ValueError:
        return "missing", None


def _resolve_secretary_root(
    wb: Any, session_path: str | None, conv_id: str, cwd: str | None
) -> tuple[str | None, int, bool, bool, bool]:
    rec = _load_local_session(session_path, conv_id)
    if rec is not None:
        return rec["workbenchRoot"], rec["maxObservedSteps"], True, rec["pausing"], rec["resuming"]
    if isinstance(cwd, str) and _safe_probe(wb, cwd) == "ready":
        return os.path.realpath(cwd), 0, False, False, False
    return None, 0, False, False, False


def _handle_secretary_cmd(
    wb: Any, employees: Any, letters: Any, cmd_arg: str,
    payload: dict[str, Any], session_path: str | None, conv_id: str, cwd: str,
) -> dict[str, Any]:
    if cmd_arg not in ("", "on", "pause", "tidy", "off", "exit", "status"):
        return _inject("[agy-secretary] 仅支持 `/secretary`、`/secretary on`、`/secretary pause`、`/secretary tidy`、`/secretary status`、`/secretary off`、`/secretary exit`。")

    if cmd_arg in ("off", "exit"):
        wb_root, _, _, _, _ = _resolve_secretary_root(wb, session_path, conv_id, cwd)
        target = wb_root or cwd
        if _safe_probe(wb, target) == "ready":
            employees.deactivate_secretary(target, conv_id)
        _update_local_session(session_path, conv_id, None)
        return _inject("已退出秘书模式。此前的秘书身份与规则均已作废失效，后续按普通对话处理。")

    if cmd_arg == "status":
        wb_root, prev_max, _, pausing, resuming = _resolve_secretary_root(wb, session_path, conv_id, cwd)
        target = wb_root or cwd
        status, state = _safe_inspect_status(wb, target)
        if status != "ready" or state is None:
            return _inject(f"[agy-secretary] 当前未激活秘书模式（工作台状态：{status}）。")
        session = state.get("secretarySession")
        active = session is not None and session.get("conversationId") == conv_id
        pending = len(letters.pending_messages(state, "secretary"))
        if active:
            if resuming:
                _update_local_session(session_path, conv_id, _session_entry(target, prev_max, pausing=pausing, resuming=False))
            label = "正在落盘暂停（本会话）" if pausing else "活跃（本会话）"
        elif session:
            label = "已被其他会话接管"
        elif state.get("secretaryPaused"):
            label = "已暂停（待续跑）"
        else:
            label = "未激活"
        return _inject(f"[agy-secretary] 秘书状态：{label}；工作台：{_safe_display_path(target)}；待领员工回信：{pending} 封。")

    if cmd_arg == "pause":
        wb_root, prev_max, _, _, _ = _resolve_secretary_root(wb, session_path, conv_id, cwd)
        target = wb_root or cwd
        status, state = _safe_inspect_status(wb, target)
        session = state.get("secretarySession") if status == "ready" and state is not None else None
        if status != "ready" or state is None or session is None or session.get("conversationId") != conv_id:
            _update_local_session(session_path, conv_id, None)
            if status != "ready" or state is None:
                reason = f"当前未激活秘书模式（工作台状态：{status}）"
            elif session is not None:
                reason = "当前会话已非活跃秘书（已被其他会话接管）"
            elif state.get("secretaryPaused"):
                return _inject("[agy-secretary] 当前已处于暂停状态（待续跑），无需重复落盘（可安全清空上下文；下次输入 `/secretary` 将自动续跑）。")
            else:
                reason = "当前未激活秘书模式"
            return _inject(f"[agy-secretary] {reason}，无需落盘，已处于非活跃状态（可安全清空上下文）。")

        pending = len(letters.pending_messages(state, "secretary"))
        pending_note = (
            f"当前信箱有 {pending} 封未领员工回信，请跳过不领取、不处理，留待下次 `/secretary` 接手。"
            if pending > 0
            else "当前信箱无未领员工回信。"
        )
        steps = _step_count(payload)
        steps_val = steps if steps is not None else prev_max
        if session_path is None or not _update_local_session(
            session_path, conv_id, _session_entry(target, steps_val, pausing=True)
        ):
            cause = "当前环境缺少 `artifactDirectoryPath`" if session_path is None else "本地会话状态文件写入失败"
            return _inject(
                f"[agy-secretary] 已进入 `/secretary pause` 落盘收尾（工作台：{_safe_display_path(target)}；命令：`{_ctl_cmd()}`），但{cause}，无法自动停机：\n"
                f"1. 请先将尚未落盘的进展与重启后应立即衔接的下一步（交接续跑点）写入对应 `project` / `followup` 笔记，以及用户决定/偏好（`user`）和已核实快照（无新增则跳过；{pending_note}）；\n"
                "2. 严格禁止调用 `mail claim`、派工（`employee launch`/`employee register`/`mail send`/`rex run`）、回收员工（`employee retire`）、挂起 `mail watch` 或开启新任务；\n"
                "3. 无法自动停机，请落盘后手动执行 `/secretary off`（注意：手动 `/secretary off` 不会记录暂停标记，下次 `/secretary` 不会自动续跑）。"
            )

        return _inject(
            f"[agy-secretary] 已进入 `/secretary pause` 落盘收尾阶段（工作台：{_safe_display_path(target)}；命令：`{_ctl_cmd()}`；工作台仍保持活跃以完成本轮落盘，本轮结束时 Hook 将自动退出秘书模式并终止后台监听）：\n"
            "1. 立刻将当前进行中任务状态、尚未落盘的重要进展以及重启后应立即衔接的下一步（交接续跑点）写入对应 `project` / `followup` 笔记，并将用户决定/偏好（`user`）及已核实但未记录的 project/PR 快照择要合并写入工作台（无新增内容则跳过写入；如 `viewsStale` 可 `render`）；\n"
            f"2. 严格禁止调用 `mail claim`（{pending_note}）；\n"
            "3. 严格禁止派工（`employee launch`/`employee register`/`mail send`/`rex run`）、回收员工（`employee retire`）、挂起后台 `mail watch` 或开启新调查/新任务；\n"
            "4. 完成后向用户简明汇报：已落盘清单（或说明无需新增落盘）、待领回信数（若有）与在途员工继续运行状态，并明确告知「本轮结束后将自动停止秘书处理，可安全清空上下文；下次输入 `/secretary` 重启时将自动接着本次工作继续推进」。"
        )

    if cmd_arg == "tidy":
        wb_root, prev_max, from_local, pausing, resuming = _resolve_secretary_root(wb, session_path, conv_id, cwd)
        target = wb_root or cwd
        status, state = _safe_inspect_status(wb, target)
        session = state.get("secretarySession") if status == "ready" and state is not None else None
        if status != "ready" or state is None or session is None or session.get("conversationId") != conv_id:
            _update_local_session(session_path, conv_id, None)
            if status != "ready" or state is None:
                return _inject(f"[agy-secretary] 当前未激活秘书模式（工作台状态：{status}），无法执行 `/secretary tidy`。请先在有效工作台输入 `/secretary` 激活。")
            if session is not None:
                return _inject("[agy-secretary] 当前会话已非活跃秘书（已被其他会话接管），已拒绝执行 `/secretary tidy`。")
            if state.get("secretaryPaused"):
                return _inject("[agy-secretary] 当前秘书处于暂停状态（待续跑），无法执行 `/secretary tidy`。请先输入 `/secretary` 恢复后再执行。")
            return _inject("[agy-secretary] 当前未激活秘书模式，无法执行 `/secretary tidy`。请先输入 `/secretary` 激活。")

        if pausing:
            return _inject(
                "[agy-secretary] 当前正处于 `/secretary pause` 落盘收尾中，已拒绝执行 `/secretary tidy`。"
                "请先完成落盘停机，或输入 `/secretary on` 取消暂停后再执行。"
            )

        steps = _step_count(payload)
        compacted = from_local and steps is not None and steps < prev_max
        next_steps = steps if (steps is not None and (not from_local or compacted or steps > prev_max)) else prev_max
        if not from_local or resuming or (steps is not None and next_steps != prev_max):
            _update_local_session(session_path, conv_id, _session_entry(target, next_steps, pausing=False, resuming=False))

        active_employees = sum(1 for t in state["trees"].values() if wb.is_tree_registered(t))
        pending = len(letters.pending_messages(state, "secretary"))
        parts: list[str] = []
        if not from_local or compacted:
            parts.append(_identity_block(target))
        pending_step = (
            f"1. 秘书信箱有 {pending} 封未领员工回信，请先运行 `{_ctl_cmd('mail claim')}` 领取并核对；\n"
            if pending > 0
            else "1. 当前信箱无未领员工回信；\n"
        )
        if active_employees == 0:
            worker_step = (
                f"2. 当前无在途登记员工（0 名），跳过员工盘点与换班；请先阅读 `{_TIDY_DOC_PATH}`（第 5 节），"
                f"结合 `{_ctl_cmd('view')}` 与只读 `git`/`gh` 命令盘点工作台 `worktrees/` 下是否存在已合入且干净的工作树；\n"
                "3. 若发现可清理候选，须逐条列出每个候选 worktree 让用户分别确认，并在执行每条 `git worktree remove` 前按第 5 节复核无在途占用且分支/`HEAD`/干净状态未漂移（绝不默认打包全删、绝不擅自删除），最后向用户汇总结果。"
            )
        else:
            worker_step = (
                f"2. 当前有 {active_employees} 名在途登记员工，请先阅读 `{_TIDY_DOC_PATH}` 并运行 `{_ctl_cmd('view')}` 盘点现状，"
                "由你综合判断每名员工归入 `idle`、`handoff`（工作中且上下文 >= 70%）或 `keep`（< 70%）：仅明确空闲且无风险的 `idle` 员工可直接 `retire --close-block`；"
                "工作中且 >= 70% 的 `handoff` 候选严禁未经用户同意直接停写/换班，须先逐个列出请用户确认；\n"
                "3. 盘点后按第 5 节用 `view` 与只读 `git`/`gh` 命令盘点 `worktrees/` 下已合入且干净的工作树，须逐条列出每个候选 worktree 让用户分别确认后再清理（绝不默认打包全删、绝不擅自删除）；\n"
                f"4. 盘点完成后一并汇报「已关掉的空闲员工」「待逐个确认是否 reset 的工作中员工（>=70%）」「待逐个确认是否清理的已合入 worktree」，仍有在途员工时重挂一次性后台 `{_ctl_cmd('mail watch')}`。"
            )
        parts.append(
            f"[agy-secretary] 已触发 `/secretary tidy` 盘点整理（工作台：{_safe_display_path(target)}；"
            f"命令：`{_ctl_cmd()}`；规程：`{_TIDY_DOC_PATH}`；在途员工：{active_employees} 名；待领员工回信：{pending} 封）：\n"
            f"{pending_step}{worker_step}"
        )
        return _inject("\n\n".join(parts))

    if not os.path.isabs(cwd):
        return _inject("[agy-secretary] 当前目录无效，无法进入秘书模式。")
    bootstrap = _load_bootstrap()
    try:
        res = bootstrap.enter_secretary_and_snapshot(cwd, conv_id)
    except ValueError as exc:
        return _inject(_format_workbench_error(exc))
    status = res["status"]
    if status == "missing":
        return _inject(f"[agy-secretary] 当前目录尚未初始化工作台，未写入任何文件。请先在专用空目录运行 `{_ctl_cmd('init')}` 初始化（初始化后将自动激活当前秘书会话）。")
    if status == "legacy":
        return _inject(f"[agy-secretary] 检测到旧版工作台（只读保护，未作任何修改）。请新建独立空目录并运行 `{_ctl_cmd('init')}` 创建 v3 工作台。")

    wb_root = res["workbenchRoot"]
    resumed = bool(res.get("resumedFromPause"))
    _update_local_session(session_path, conv_id, _session_entry(wb_root, _step_count(payload) or 0, resuming=resumed))
    parts = [_identity_block(wb_root), res["snapshot"]]
    pending = int(res.get("pending", 0))
    if resumed:
        if pending > 0:
            mail_step = f"1. 秘书信箱有 {pending} 封未领员工回信，请立即运行 `{_ctl_cmd('mail claim')}` 查看并处理；\n"
        else:
            mail_step = "1. 当前信箱无未领员工回信；\n"
        parts.append(
            "[agy-secretary] 本次会话系从 `/secretary pause` 自动恢复重启（`trigger: resume`）。"
            "不要停在简报现状或等待用户再次 push，请立即自主接续上次会话继续推进：\n"
            f"{mail_step}"
            "2. 结合快照并按需 `notes read` 读取相关 `project` / `followup` 笔记中的交接续跑点，继续在既定授权范围内推进任务与派工/验收；\n"
            f"3. 若当前有在途员工且无其他立即可做的推进动作，请立即用 `run_command(WaitMsBeforeAsync=500, IsDaemon=false)` 后台挂起一次性 `{_ctl_cmd('mail watch')}` 等待回信，切勿在未挂起监听时直接停机；\n"
            "4. 仅当全部事项完结，或遇到必须由用户拍板的阻塞/缺授权事项时，才停下向用户汇报请示。"
        )
    elif pending > 0:
        parts.append(f"[agy-secretary] 秘书信箱有 {pending} 封员工新回信，请运行 `{_ctl_cmd('mail claim')}` 查看并处理。")
    return _inject("\n\n".join(parts))


def _handle_secretary(event: str, payload: dict[str, Any], cmd_arg: str | None, session_path: str | None) -> dict[str, Any]:
    wb, employees, letters = _load_modules()
    conv_id = payload["conversationId"]
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else ""
    if cmd_arg is not None:
        return _handle_secretary_cmd(wb, employees, letters, cmd_arg, payload, session_path, conv_id, cwd)

    wb_root, prev_max, from_local, pausing, resuming = _resolve_secretary_root(wb, session_path, conv_id, cwd)
    if not wb_root:
        return {}
    try:
        if event == "PreInvocation":
            steps = _step_count(payload)
            compacted = from_local and steps is not None and steps < prev_max
            newly_attached = session_path is not None and not from_local
            need_bootstrap = compacted or newly_attached
            inv = payload.get("invocationNum")
            new_turn = inv is None or (type(inv) is int and inv == 0)
            cleared_resuming = False
            if resuming and new_turn:
                resuming = False
                cleared_resuming = True
            parts: list[str] = []
            with wb.inspect_desk(wb_root) as (status, desk_fd, cfg, state):
                session = state.get("secretarySession") if status == "ready" and state is not None else None
                if session is None or session.get("conversationId") != conv_id:
                    _update_local_session(session_path, conv_id, None)
                    return {}
                if need_bootstrap:
                    assert cfg is not None
                    bootstrap = _load_bootstrap()
                    trigger = "compacted" if compacted else "newly_attached"
                    pending = len(letters.pending_messages(state, "secretary"))
                    parts.append(_identity_block(wb_root))
                    parts.append(
                        bootstrap.build_snapshot(
                            desk_fd, wb_root, cfg, state, trigger=trigger, pending_secretary=pending
                        )
                    )
                    if compacted:
                        skill_block = bootstrap.render_skill_block(_PLUGIN_ROOT)
                        if skill_block:
                            parts.append(skill_block)
            if cleared_resuming:
                next_steps = steps if (steps is not None and (compacted or steps > prev_max)) else prev_max
                _update_local_session(session_path, conv_id, _session_entry(wb_root, next_steps, pausing=pausing, resuming=False))
            if pausing:
                if compacted or new_turn:
                    parts.append(
                        f"[agy-secretary] 当前仍处于 `/secretary pause` 落盘收尾中（工作台：{_safe_display_path(wb_root)}；命令：`{_ctl_cmd()}`）："
                        "仅完成工作台落盘收尾即可在本轮结束时自动停机；严禁调用 `mail claim`、派工、回收或挂起 `mail watch`。"
                        "如需取消暂停请输 `/secretary on`，立即退出请输 `/secretary off`。"
                    )
            else:
                if resuming and compacted:
                    parts.append(
                        "[agy-secretary] 当前仍在 `/secretary pause` 自动续跑回合内：请结合上方重注入的快照与相关笔记交接续跑点继续自主推进；"
                        f"若有未领回信请先 `{_ctl_cmd('mail claim')}`，若仍有在途员工待回报请在停机前先用 `run_command(WaitMsBeforeAsync=500, IsDaemon=false)` 后台挂起一次性 `{_ctl_cmd('mail watch')}`。"
                    )
                wake_res = letters.wake(wb_root, cwd=cwd or wb_root, conversation_id=conv_id)
                if wake_res.get("wake"):
                    n = int(wake_res.get("count", 1))
                    parts.append(f"[agy-secretary] 秘书信箱有 {n} 封员工新回信，请运行 `{_ctl_cmd('mail claim')}` 查看并处理。")
            if not cleared_resuming:
                if newly_attached:
                    _update_local_session(session_path, conv_id, _session_entry(wb_root, steps or 0, pausing=pausing, resuming=resuming))
                elif steps is not None and (compacted or steps > prev_max):
                    _update_local_session(session_path, conv_id, _session_entry(wb_root, steps, pausing=pausing, resuming=resuming))
            return _inject("\n\n".join(parts)) if parts else {}

        if event == "Stop" and payload.get("terminationReason") == "NO_TOOL_CALL" and _not_continuing(payload):
            state = wb.load(wb_root)
            session = state.get("secretarySession")
            if session is None or session.get("conversationId") != conv_id:
                _update_local_session(session_path, conv_id, None)
                return {}
            if pausing:
                employees.deactivate_secretary(wb_root, conv_id, paused=True)
                _update_local_session(session_path, conv_id, None)
                return {}
            if letters.pending_messages(state, "secretary"):
                reason = f"秘书信箱仍有未领取的员工回信，请先运行 `{_ctl_cmd('mail claim')}` 查看。"
                if resuming:
                    steps = _step_count(payload)
                    next_steps = max(prev_max, steps) if steps is not None else prev_max
                    _update_local_session(session_path, conv_id, _session_entry(wb_root, next_steps, pausing=False, resuming=False))
                    has_active_employees = any(wb.is_tree_registered(t) for t in state["trees"].values())
                    if has_active_employees and not wb.is_watcher_active(wb_root, "secretary", session["generation"]):
                        reason += (
                            "领信处理完后若仍有待回报的在途员工且无活跃监听，"
                            f"请先用 `run_command(WaitMsBeforeAsync=500, IsDaemon=false)` 后台挂起一次性 `{_ctl_cmd('mail watch')}` 再停机。"
                        )
                return {"decision": "continue", "reason": reason}
            if resuming:
                steps = _step_count(payload)
                next_steps = max(prev_max, steps) if steps is not None else prev_max
                if not _update_local_session(session_path, conv_id, _session_entry(wb_root, next_steps, pausing=False, resuming=False)):
                    return {}
                has_active_employees = any(wb.is_tree_registered(t) for t in state["trees"].values())
                if has_active_employees and not wb.is_watcher_active(wb_root, "secretary", session["generation"]):
                    return {
                        "decision": "continue",
                        "reason": (
                            "本次为 `/secretary pause` 恢复续跑，工作台仍有已登记员工且后台 `mail watch` 尚未挂起；"
                            f"若仍有待回报任务，请先用 `run_command(WaitMsBeforeAsync=500, IsDaemon=false)` 后台挂起一次性 `{_ctl_cmd('mail watch')}` 等信后再停机"
                            "（若全部事项已完结，请直接说明）。"
                        ),
                    }
    except (OSError, PermissionError, ValueError):
        return {}
    return {}


def dispatch_hook(payload: dict[str, Any], env: dict[str, str] | None = None) -> dict[str, Any]:
    """Dispatch PreInvocation or Stop hook with a zero-heavy-import normal fast path."""
    if not isinstance(payload, dict):
        return {}
    event = payload.get("hookEventName")
    if event not in ("PreInvocation", "Stop") or not _is_top_level(payload):
        return {}

    source_env = os.environ if env is None else env
    if any(key in source_env for key in _EMP_ENV_KEYS):
        return _handle_employee(event, payload, dict(source_env))

    cmd_arg = _parse_secretary_cmd(payload)
    session_path = _session_file_path(payload)
    if cmd_arg is None:
        has_session_file = session_path is not None and os.path.isfile(session_path)
        if not has_session_file:
            cwd = payload.get("cwd")
            if not isinstance(cwd, str) or not os.path.isdir(os.path.join(cwd, ".secretary")):
                return {}
    return _handle_secretary(event, payload, cmd_arg, session_path)


def main() -> int:
    try:
        raw = sys.stdin.buffer.read().decode("utf-8") if hasattr(sys.stdin, "buffer") else sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        result = dispatch_hook(payload) if isinstance(payload, dict) else {}
    except Exception:  # noqa: BLE001
        result = {}
    line = json.dumps(result, ensure_ascii=True, separators=(",", ":")) + "\n"
    try:
        if hasattr(sys.stdout, "buffer"):
            sys.stdout.buffer.write(line.encode("ascii"))
            sys.stdout.buffer.flush()
        else:
            sys.stdout.write(line)
            sys.stdout.flush()
    except OSError:
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, 1)
            os.close(devnull)
        except OSError:
            pass
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
