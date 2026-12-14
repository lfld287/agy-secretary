"""Scenario-based dispatch brief builders and PR spec/comment helpers."""

from __future__ import annotations

import os
import re
import shlex
from typing import Any

try:
    import pr_comments
except ImportError:  # pragma: no cover
    from . import pr_comments

DISPATCH_TASKS = (
    "check-comments",
    "review-pr",
    "fix-ci",
    "fix-conflict",
    "create-pr",
    "custom",
)

_PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PR_URL_RE = re.compile(
    r"^https?://github\.com/([^/\s]+/[^/\s]+)/pull/([1-9]\d*)(?:[/?#].*)?$"
)
_PR_REPO_RE = re.compile(r"^([^/\s#]+/[^/\s#]+)#([1-9]\d*)$")
_PR_NUM_RE = re.compile(r"^#?([1-9]\d*)$")


def parse_pr_spec(spec: str) -> tuple[str | None, int]:
    """Parse a GitHub PR URL, owner/repo#num, #num, or num into (repo, number)."""
    if not isinstance(spec, str):
        raise ValueError(f"Invalid PR spec: {spec!r}")
    raw = spec.strip()
    if not raw:
        raise ValueError(f"Invalid PR spec: {spec!r}")
    for pattern, has_repo in (
        (_PR_URL_RE, True),
        (_PR_REPO_RE, True),
        (_PR_NUM_RE, False),
    ):
        match = pattern.match(raw)
        if match:
            if has_repo:
                return match.group(1), int(match.group(2))
            return None, int(match.group(1))
    raise ValueError(f"Invalid PR spec: {spec!r}")


def select_actionable_comments(
    pr: dict[str, Any],
    *,
    viewer_login: str | None = None,
    thread_ids: list[str] | None = None,
    comment_ids: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Normalize PR items and filter to actionable or explicitly targeted comments."""
    items = pr_comments.normalize_pr_items(pr, viewer_login=viewer_login)
    t_list = [str(tid).strip() for tid in (thread_ids or []) if str(tid).strip()]
    c_list = [str(cid).strip() for cid in (comment_ids or []) if str(cid).strip()]

    if t_list or c_list:
        t_set = set(t_list)
        c_set = set(c_list)
        found_t = {
            str(item.get("id") or "")
            for item in items
            if item.get("kind") == "review_thread" and str(item.get("id") or "") in t_set
        }
        found_c = {
            str(item.get("id") or "")
            for item in items
            if item.get("kind") == "issue_comment" and str(item.get("id") or "") in c_set
        }
        missing_t = sorted(t_set - found_t)
        missing_c = sorted(c_set - found_c)
        if missing_t or missing_c:
            parts: list[str] = []
            if missing_t:
                parts.append(f"thread_ids={missing_t}")
            if missing_c:
                parts.append(f"comment_ids={missing_c}")
            raise ValueError("Requested PR comment ID(s) not found: " + ", ".join(parts))

        return [
            item
            for item in items
            if (item.get("kind") == "review_thread" and str(item.get("id") or "") in t_set)
            or (item.get("kind") == "issue_comment" and str(item.get("id") or "") in c_set)
        ]

    return [item for item in items if not item.get("awaitingReviewer")]


def _build_swarm_opener(brief: str, *, swarm_addon_path: str) -> str:
    native_swarm_skill_path = os.path.expanduser(
        "~/.gemini/antigravity-cli/builtin/skills/native_swarm/SKILL.md"
    )
    return (
        "请立即进入 /swarm 协调模式（因 CLI --prompt-interactive 会吞掉首行裸 /swarm，故由本指令显式激活）：\n"
        f"1. 第一步必先读取 `{native_swarm_skill_path}`（若存在则同时读取 `{swarm_addon_path}`）；\n"
        "2. 读完后立即作为 Coordinator 调用 `swarm` 工具（`title`、`add`）组建 Swarm 团队协作完成任务，严禁退化为单 Agent 直接操作业务代码或绕过 Swarm。\n"
        "\n"
        f"{brief}"
    )


def build_swarm_launch_opener(brief: str) -> str:
    """Build explicit /swarm coordinator activation opener for antigravity launch."""
    swarm_addon_path = os.path.expanduser(
        "~/.gemini/config/plugins/agy-fleet/rules/swarm-addon.md"
    )
    return _build_swarm_opener(brief, swarm_addon_path=swarm_addon_path)


def format_employee_prompt(
    brief: str,
    *,
    agent: str = "antigravity",
    route_mode: str = "launch",
    plugin_root: str | None = None,
) -> str:
    """Format the prompt delivered to an employee based on agent and route mode."""
    if agent != "antigravity":
        return brief
    if route_mode in ("launch", "agent_launch"):
        if plugin_root and plugin_root.strip():
            addon_path = os.path.join(
                os.path.abspath(plugin_root.strip()), "rules", "swarm-addon.md"
            )
            return _build_swarm_opener(brief, swarm_addon_path=addon_path)
        return build_swarm_launch_opener(brief)
    return f"请在当前活跃的 /swarm 协调会话中继续执行以下任务：\n\n{brief}"


def _format_ahead_behind(value: Any) -> str:
    if isinstance(value, dict):
        ahead = value.get("ahead")
        behind = value.get("behind")
        if ahead is not None or behind is not None:
            return f"+{ahead or 0}/-{behind or 0}"
    return str(value) if value else "unknown"


def _resolve_title(
    task: str,
    title: str | None,
    pr: dict[str, Any] | None,
    worktree: dict[str, Any] | None,
) -> str:
    if title and title.strip():
        return title.strip()
    if pr:
        repo = str(pr.get("repo") or pr.get("repository") or "").strip()
        num = pr.get("number")
        if repo and num:
            target = f"{repo}#{num}"
        elif num:
            target = f"#{num}"
        else:
            target = str(pr.get("title") or "PR")
    elif worktree:
        target = str(
            worktree.get("name")
            or worktree.get("id")
            or worktree.get("branchShort")
            or worktree.get("path")
            or "worktree"
        )
    else:
        target = "task"
    return f"[{task}] {target}"


def _format_context_lines(
    pr: dict[str, Any] | None,
    worktree: dict[str, Any] | None,
) -> list[str]:
    if not pr and not worktree:
        return []
    lines = ["## 工作区与 PR 上下文"]
    if worktree:
        wt_path = worktree.get("path") or ""
        wt_branch = worktree.get("branchShort") or worktree.get("headBranch") or worktree.get("branch") or ""
        lines.extend([
            f"- 工作区绝对路径: `{wt_path}`" if wt_path else "- 工作区绝对路径: (未提供)",
            f"- Worktree: id={worktree.get('id') or ''} | name={worktree.get('name') or ''} | branch={wt_branch}",
            f"- 本地状态: dirtyCount={worktree.get('dirtyCount', 0)} | aheadBehind={_format_ahead_behind(worktree.get('aheadBehind'))}",
        ])
    if pr:
        repo = pr.get("repo") or pr.get("repository") or ""
        num = pr.get("number") or ""
        lines.extend([
            f"- PR: {repo}#{num} ({pr.get('url') or ''})",
            f"- 标题: {pr.get('title') or ''}",
            f"- 分支: {pr.get('headRefName') or ''} -> {pr.get('baseRefName') or 'main'} (headRefOid: {pr.get('headRefOid') or ''}, isDraft: {bool(pr.get('isDraft'))})",
            f"- 合并/检查状态: mergeable={pr.get('mergeable') or 'UNKNOWN'} | mergeStateStatus={pr.get('mergeStateStatus') or 'UNKNOWN'} | requiredChecksState={pr.get('requiredChecksState') or 'unknown'}",
        ])
    return lines


def _format_comment_items(comments: list[dict[str, Any]] | None) -> list[str]:
    if not comments:
        return ["- （未显式传入评论列表；请先核查当前 PR 的未解决评论与最新对话。）"]
    lines: list[str] = []
    for idx, item in enumerate(comments, start=1):
        kind = str(item.get("kind") or "comment")
        cid = str(item.get("id") or "")
        key = str(item.get("key") or "")
        author = str(item.get("author") or "unknown")
        path = item.get("path")
        line = item.get("line")
        loc = f"{path}:{line}" if path and line is not None else (str(path) if path else "PR conversation")
        fp = str(item.get("fingerprint") or "")
        url = str(item.get("url") or "")
        body = str(item.get("body") or item.get("bodySnippet") or "").strip()
        lines.append(f"### 评论 {idx}: `{kind}` id=`{cid}`")
        if key:
            lines.append(f"- key: `{key}`")
        lines.append(f"- 作者: `{author}` | 位置: `{loc}`")
        if fp:
            lines.append(f"- fingerprint: `{fp}`")
        if url:
            lines.append(f"- 链接: {url}")
        if body:
            lines.append(f"- 内容:\n  > " + body.replace("\n", "\n  > "))
    return lines


def _format_check_lines(pr: dict[str, Any] | None) -> list[str]:
    checks = (pr or {}).get("requiredChecks") or []
    if not checks:
        return ["- （当前 PR 未附带 requiredChecks 快照，请执行 `gh pr checks` 查看最新状态。）"]
    lines = ["### Required Checks 快照"]
    for chk in checks:
        if not isinstance(chk, dict):
            continue
        name = chk.get("name") or "unknown"
        bucket = chk.get("bucket") or ""
        state = chk.get("state") or ""
        link = str(chk.get("link") or "").strip()
        suffix = f" | {link}" if link else ""
        lines.append(f"- `{name}`: bucket={bucket} | state={state}{suffix}")
    return lines


def build_task_brief(
    *,
    task: str,
    title: str | None = None,
    pr: dict[str, Any] | None = None,
    worktree: dict[str, Any] | None = None,
    instruction: str = "",
    comments: list[dict[str, Any]] | None = None,
    base_branch: str | None = None,
    plugin_root: str | None = None,
    workbench_root: str | None = None,
    employee_id: str | None = None,
    state_dir: str | None = None,
) -> tuple[str, str]:
    """Build (resolved_title, brief_text) for one of the DISPATCH_TASKS scenarios."""
    if task not in DISPATCH_TASKS:
        raise ValueError(f"Unsupported task {task!r}; expected one of {DISPATCH_TASKS}")

    clean_instruction = (instruction or "").strip()
    if task == "custom" and not clean_instruction:
        raise ValueError("custom task requires non-empty instruction")

    resolved_title = _resolve_title(task, title, pr, worktree)
    resolved_plugin_root = (
        os.path.abspath(plugin_root.strip())
        if plugin_root and plugin_root.strip()
        else _PLUGIN_ROOT
    )
    q_ctl = shlex.quote(os.path.join(resolved_plugin_root, "scripts", "secretaryctl.py"))
    wb_clean = workbench_root.strip() if isinstance(workbench_root, str) else ""
    emp_clean = employee_id.strip() if isinstance(employee_id, str) else ""
    state_clean = state_dir.strip() if isinstance(state_dir, str) else ""

    wt_path = str((worktree or {}).get("path") or ((pr or {}).get("worktree") or {}).get("path") or "")
    lines: list[str] = [f"## 任务: {resolved_title}"]

    ctx_lines = _format_context_lines(pr, worktree)
    if ctx_lines:
        lines.extend(["", *ctx_lines])

    lines.append("")
    if task == "check-comments":
        repo_val = str((pr or {}).get("repo") or (pr or {}).get("repository") or "<OWNER/REPO>")
        pr_num_val = str((pr or {}).get("number") or "<PR_NUMBER>")
        wb_flag = f" --workbench {shlex.quote(os.path.abspath(wb_clean))}" if wb_clean else ""
        lines.extend([
            "## 任务要求（PR 评论核查与处理）",
            "### 三项核查门禁（处理每条评论前必须逐项验证）",
            "1. **属实**：核实评论指出的问题在当前代码与上下文中是否真实存在；",
            "2. **非过度防御**：确认修复具有明确收益，避免无意义的防御性代码或脱离需求的过度设计；",
            "3. **本 PR 引入或放大**：确认问题由本 PR 改动引入或放大，而非无关的历史遗留问题。",
            "- 对确认需修改的条目，遵循 `plan -> work -> cross review` 流程实现最小修复并验证后提交推送。",
            "",
            "### 目标评论列表",
            *_format_comment_items(comments),
            "",
            "### GitHub 回复与本地状态回调命令",
            f"- 回复 review thread（按需加 `--resolve`）：`python3 {q_ctl} pr reply-thread --thread-id <THREAD_ID> --body \"...\" --resolve`",
            f"- 回复 issue comment：`python3 {q_ctl} pr reply-comment --repo {shlex.quote(repo_val)} --pr {pr_num_val} --body \"...\"`",
            f"- 标记本地评论状态：`python3 {q_ctl} pr mark-comment{wb_flag} --id <COMMENT_KEY> --status <resolved|auto_fixed|ignored|needs_human> --expected-fingerprint <FINGERPRINT> --note \"...\"`",
        ])
        if state_clean:
            lines.append(f"- 状态目录参考: `{state_clean}`")

    elif task == "review-pr":
        base_ref = (base_branch or "").strip() or (pr or {}).get("baseRefName") or "main"
        lines.extend([
            "## 任务要求（只读 cross review）",
            f"- 仅执行只读 `cross review`：对照 `git diff {base_ref}...HEAD` 与相关调用链审查正确性、边界条件、回归风险与测试覆盖。",
            "- 严禁修改代码、严禁 commit、严禁 push、严禁在 GitHub 回复或 resolve 任何评论。",
        ])

    elif task == "fix-ci":
        lines.extend([
            "## 任务要求（CI 修复）",
            *_format_check_lines(pr),
            "- 使用 `gh pr checks` / `gh run view --log-failed` 定位真实失败或待检原因并本地复现。",
            "- 遵循 `plan -> work -> cross review` 流程：规划最小修复 -> 在工作区实现并运行对应验证 -> 交叉审查通过后 commit & push。",
        ])

    elif task == "fix-conflict":
        base_ref = (base_branch or "").strip() or (pr or {}).get("baseRefName") or "main"
        dirty_count = int((worktree or {}).get("dirtyCount") or 0)
        lines.extend([
            "## 任务要求（解决合并冲突）",
            f"- 目标基线分支: `{base_ref}`（当前 aheadBehind={_format_ahead_behind((worktree or {}).get('aheadBehind'))}，dirtyCount={dirty_count}）。",
            "- 脏工作区保护：开始前先检查是否存在未提交脏改动；若存在冲突的未提交脏改动，立即停止并汇报阻塞，严禁执行 `git reset --hard` 或覆盖现有改动。",
            f"- 更新并对照 `{base_ref}` 解决冲突，运行相关测试验证，遵循 `plan -> work -> cross review` 流程后再 commit & push。",
        ])

    elif task == "create-pr":
        wt_id = str((worktree or {}).get("id") or "")
        wt_sel = f"id:{wt_id}" if wt_id else (f"path:{wt_path}" if wt_path else "<worktree>")
        base_ref = (base_branch or "").strip() or (pr or {}).get("baseRefName") or "main"
        lines.extend([
            "## 任务要求（创建 PR 并回绑）",
            f"- 目标基线分支: `{base_ref}`。先确认分支改动、提交状态与测试结果，遵循 `plan -> work -> cross review` 流程完成整理与验证后推送分支并创建 PR。",
            f"- 创建 PR 后必须执行 Orca 补挂关联：`orca worktree set --worktree {shlex.quote(wt_sel)} --pr <num> --json`。",
        ])

    elif task == "custom":
        lines.extend([
            "## 任务要求",
            clean_instruction,
            "",
            "## 流程提醒",
            "- 若涉及代码或修复改动，遵循 `plan -> work -> cross review` 流程；若为纯审查/只读分析任务，仅执行 `cross review` 且不修改代码。",
        ])

    if task != "custom" and clean_instruction:
        lines.extend(["", "## 补充要求", clean_instruction])

    lines.append("")
    lines.append("## 边界与汇报要求")
    if task == "review-pr":
        scope_note = f"在 `{wt_path}` 内" if wt_path else "在目标工作区内"
        lines.extend([
            f"- 仅限{scope_note}只读核查；严禁修改代码、严禁 commit、严禁 push（包括 `git push --force`），严禁在 GitHub 擅自回复或 resolve。",
            "- 结束时输出结构化审查结论（问题分级、文件路径与行号、依据与建议）。",
        ])
    else:
        scope_note = f"在 `{wt_path}` 内" if wt_path else "在目标工作区内"
        lines.extend([
            f"- 仅限{scope_note}操作，严禁擅自切换分支或跨工作区修改；严禁 `git push --force`（除非补充要求显式授权）。",
            "- 若遇到与任务冲突的未提交脏改动，立即停止并汇报阻塞，严禁执行 `git reset --hard` 或覆盖现有改动。",
        ])

    if wb_clean and emp_clean:
        q_wb = shlex.quote(os.path.abspath(wb_clean))
        q_emp = shlex.quote(emp_clean)
        callback_cmd = (
            f"python3 {q_ctl} employee report --workbench {q_wb} "
            f"--id {q_emp} --status done --summary \"...\""
        )
        lines.extend([
            "- 完成、阻塞或阶段汇报时必须执行回调命令（按需将 `--status` 替换为 `done`、`blocked`、`needs_human`、`working` 或 `waiting_review`）：",
            f"  `{callback_cmd}`",
        ])

    return resolved_title, "\n".join(lines)
