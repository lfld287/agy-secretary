#!/usr/bin/env python3
"""Unified JSON/Markdown CLI entrypoint for secretary workbench, radar, PR, and employee dispatch."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sys
from typing import Any

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import employee_dispatch  # noqa: E402
import pr_comments  # noqa: E402
import radar  # noqa: E402
from dispatch_briefs import FIXED_REX_WAKE_MESSAGE, parse_pr_spec  # noqa: E402
from employee_dispatch import (  # noqa: E402
    EXIT_BAD_ARGS,
    EXIT_ERROR,
    EXIT_NEEDS_HUMAN,
    EXIT_OK,
    EXIT_SKIP_BUSY,
)
from git_worktrees import discover_git_worktrees, set_worktree_link  # noqa: E402
from github_pr import reply_issue_comment, reply_review_thread  # noqa: E402
from mailbox import (  # noqa: E402
    ENV_ROOT,
    MailboxAuthError,
    MailboxConflictError,
    MailboxCorruptError,
    MailboxError,
    MailboxNotFoundError,
    SECRETARY_ACTOR,
    claim_messages,
    detect_caller_env,
    is_watcher_active,
    list_endpoints,
    list_inbox,
    retire_endpoint,
    send_message,
    watch_mailbox,
)
from rex_runtime import (  # noqa: E402
    collect_agy_state,
    read_terminal_screen_tail,
    wake_idle_rex_block,
)
from state_store import load_json_safe  # noqa: E402
from workbench import (  # noqa: E402
    EMPLOYEE_TERMINAL_STATUSES,
    LEDGER_FILE,
    SECRETARY_DIR,
    WORKBENCH_CONFIG,
    WorkbenchContext,
    WorkbenchValidationError,
    add_item,
    archive_inbox_file,
    default_workbench_config,
    init_workbench,
    list_employees,
    list_items,
    load_workbench_config,
    require_workbench,
    resolve_workbench,
    tidy_workbench,
    update_item,
    update_workbench_config,
    upsert_employee,
)


class _JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise ValueError(message)


def _emit(
    *,
    ok: bool,
    status: str,
    data: Any = None,
    warnings: list[str] | None = None,
    error: str | None = None,
    exit_code: int = EXIT_OK,
) -> int:
    payload = {
        "ok": ok,
        "status": status,
        "data": data,
        "warnings": list(warnings or []),
        "error": error,
    }
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return exit_code


def _resolve_ctx(args: argparse.Namespace) -> WorkbenchContext:
    return resolve_workbench(getattr(args, "workbench", None))


def _resolve_mail_ctx(args: argparse.Namespace) -> WorkbenchContext:
    wb_arg = getattr(args, "workbench", None)
    if wb_arg:
        return resolve_workbench(wb_arg)
    env_root = os.environ.get(ENV_ROOT)
    if isinstance(env_root, str) and env_root.strip():
        state_dir = os.path.abspath(os.path.expanduser(env_root.strip()))
        norm_state = os.path.normpath(state_dir)
        cfg_path = os.path.join(norm_state, WORKBENCH_CONFIG)
        if os.path.basename(norm_state) == SECRETARY_DIR and os.path.isfile(cfg_path):
            return WorkbenchContext(
                root=os.path.dirname(norm_state),
                has_workbench=True,
                state_dir=norm_state,
                cwd=os.getcwd(),
            )
        return WorkbenchContext(
            root=None,
            has_workbench=False,
            state_dir=norm_state,
            cwd=os.getcwd(),
        )
    return resolve_workbench(None)


def _parse_agy_args(raw_values: list[str]) -> list[str]:
    parsed: list[str] = []
    for item in raw_values:
        text = str(item).strip()
        if not text:
            continue
        chunks = [c.strip() for c in text.split(",")] if "," in text else [text]
        for chunk in chunks:
            if not chunk:
                continue
            try:
                parsed.extend(shlex.split(chunk))
            except ValueError:
                parsed.extend(chunk.split())
    return parsed


def _sanitize_endpoint(ep: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(ep, dict):
        return None
    clean = dict(ep)
    if clean.get("generation"):
        clean["generation"] = "<redacted>"
    return clean


def _sanitize_employee(emp: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(emp, dict):
        return None
    clean = dict(emp)
    if clean.get("mailGeneration"):
        clean["mailGeneration"] = "<redacted>"
    return clean


def _sanitize_message(msg: dict[str, Any]) -> dict[str, Any]:
    clean = dict(msg)
    if clean.get("generation"):
        clean["generation"] = "<redacted>"
    return clean


def _require_secretary_caller() -> None:
    caller = detect_caller_env(os.environ)
    if caller.get("role") != "secretary":
        raise MailboxAuthError("Only the secretary may run this command.")


def _enforce_bound_coordinator_conv_id(
    state_dir: str,
    caller: dict[str, Any],
    conv_id: str | None,
) -> None:
    if caller.get("role") != "employee":
        return
    if isinstance(conv_id, str) and conv_id.strip():
        return
    if os.path.realpath(str(caller.get("root") or "")) != os.path.realpath(state_dir):
        return
    mailbox_file = os.path.join(os.path.abspath(state_dir), "mailbox", "mailbox.json")
    if not os.path.isfile(mailbox_file):
        return
    caller_addr = str(caller.get("id") or "")
    ep = next(
        (
            item
            for item in list_endpoints(state_dir, include_retired=False)
            if item.get("address") == caller_addr
        ),
        None,
    )
    if isinstance(ep, dict):
        bound_cid = ep.get("coordinatorConversationId")
        if isinstance(bound_cid, str) and bound_cid.strip():
            raise MailboxAuthError(
                "Missing ANTIGRAVITY_CONVERSATION_ID for endpoint with bound coordinatorConversationId"
            )


def _handle_brief(args: argparse.Namespace) -> int:
    ctx = _resolve_ctx(args)
    res = radar.build_brief(
        ctx,
        scope=args.scope,
        repo=args.repo,
        include_screens=bool(args.with_screens),
        fetch_required_checks=not args.no_required_checks,
    )
    is_busy = res.get("status") == "busy"
    ok = bool(res.get("ok", True)) and not is_busy
    exit_code = EXIT_SKIP_BUSY if is_busy else (EXIT_OK if ok else EXIT_ERROR)
    if args.format == "markdown":
        print(radar.format_brief_markdown(res))
        return exit_code
    return _emit(
        ok=ok,
        status=str(res.get("status") or ("ok" if ok else "error")),
        data=res,
        warnings=res.get("warnings"),
        error=res.get("error") or (res.get("reason") if is_busy else None),
        exit_code=exit_code,
    )


def _handle_dispatch(args: argparse.Namespace) -> int:
    _require_secretary_caller()
    ctx = _resolve_ctx(args)
    grant_overrides: dict[str, bool] = {}
    if args.edit is not None:
        grant_overrides["edit"] = bool(args.edit)
    if args.commit is not None:
        grant_overrides["commit"] = bool(args.commit)
    if args.push is not None:
        grant_overrides["push"] = bool(args.push)
    if args.github_write is not None:
        grant_overrides["githubWrite"] = bool(args.github_write)
    if args.read_only:
        grant_overrides["read_only"] = True

    res = employee_dispatch.dispatch_employee(
        ctx,
        task=args.task,
        pr_spec=args.pr,
        worktree=args.worktree,
        new_worktree=bool(args.new_worktree),
        title=args.title,
        instruction=args.instruction,
        instruction_file=args.instruction_file,
        thread_ids=args.thread_id,
        comment_ids=args.comment_id,
        base_branch=args.base_branch,
        repo=args.repo,
        scope=args.scope,
        agent=args.agent,
        worktree_name=args.name,
        branch=args.branch,
        dry_run=bool(args.dry_run),
        grants=grant_overrides if grant_overrides else None,
        read_only=bool(args.read_only),
        queue_if_busy=bool(args.queue),
        wake_rex=bool(args.wake_rex),
        rex_session=args.rex_session,
    )
    if isinstance(res, dict) and isinstance(res.get("employee"), dict):
        res = dict(res)
        res["employee"] = _sanitize_employee(res["employee"])
    exit_code = int(res.get("exitCode", EXIT_ERROR))
    if args.format == "markdown":
        print(employee_dispatch.format_dispatch_markdown(res))
        return exit_code
    return _emit(
        ok=bool(res.get("ok")),
        status=str(res.get("status") or ("ok" if res.get("ok") else "error")),
        data=res,
        warnings=res.get("warnings"),
        error=res.get("error"),
        exit_code=exit_code,
    )


def _handle_workbench(args: argparse.Namespace) -> int:
    target = os.path.abspath(os.path.expanduser(args.workbench)) if args.workbench else os.getcwd()
    res = init_workbench(target, allow_force=bool(args.force))
    return _emit(ok=True, status="initialized", data=res, warnings=res.get("warnings"))


def _handle_config(args: argparse.Namespace) -> int:
    ctx = _resolve_ctx(args)
    if args.subcommand == "show":
        if ctx.has_workbench and ctx.root:
            _, warns = load_json_safe(
                os.path.join(ctx.root, SECRETARY_DIR, WORKBENCH_CONFIG),
                default_workbench_config,
            )
            cfg = load_workbench_config(ctx.root)
        else:
            cfg, warns = default_workbench_config(), []
        data = {
            **cfg,
            "hasWorkbench": ctx.has_workbench,
            "root": ctx.root,
            "stateDir": ctx.state_dir,
        }
        return _emit(ok=True, status="ok", data=data, warnings=warns)

    if args.rex is not None and args.orca is not None and args.rex != args.orca:
        return _emit(
            ok=False,
            status="bad_args",
            error=f"Conflicting values for --rex ({args.rex}) and deprecated alias --orca ({args.orca})",
            exit_code=EXIT_BAD_ARGS,
        )

    root = require_workbench(ctx)
    patch: dict[str, Any] = {}
    caps: dict[str, bool] = {}
    for flag, key in (
        ("rex", "rex"),
        ("orca", "orca"),
        ("mailbox", "mailbox"),
        ("github", "github"),
        ("linear", "linear"),
        ("pr_comments", "prComments"),
    ):
        val = getattr(args, flag)
        if val is not None:
            caps[key] = val == "on"
    if args.archive_days is not None:
        patch["archiveAfterDays"] = args.archive_days
    lin: dict[str, Any] = {}
    if args.linear_team is not None:
        lin["team"] = args.linear_team
    if args.linear_project is not None:
        lin["project"] = args.linear_project
    if lin:
        patch["linear"] = lin

    upd_kwargs: dict[str, Any] = {}
    if caps:
        upd_kwargs["capabilities"] = caps
    if args.rex_session is not None:
        upd_kwargs["rex_session"] = args.rex_session
    if args.rex_fallback_wake is not None:
        upd_kwargs["rex_fallback_wake"] = args.rex_fallback_wake == "on"
    if args.agy_args is not None:
        upd_kwargs["agy_args"] = _parse_agy_args(args.agy_args)
    if args.add_repo_root:
        upd_kwargs["add_repo_root"] = args.add_repo_root
    if args.remove_repo_root:
        upd_kwargs["remove_repo_root"] = args.remove_repo_root
    if args.add_repo:
        upd_kwargs["add_repo"] = args.add_repo
    if args.remove_repo:
        upd_kwargs["remove_repo"] = args.remove_repo
    if args.worktree_base is not None:
        upd_kwargs["worktree_base_dir"] = args.worktree_base

    cfg = update_workbench_config(root, patch or None, **upd_kwargs)
    return _emit(ok=True, status="updated", data=cfg, warnings=cfg.get("warnings"))


def _handle_item(args: argparse.Namespace) -> int:
    root = require_workbench(_resolve_ctx(args))
    if args.subcommand == "add":
        tags = [t.strip() for t in args.tags.split(",") if t.strip()] if args.tags else None
        item = add_item(
            root,
            kind=args.kind,
            title=args.title,
            detail=args.detail or "",
            priority=args.priority,
            due_at=args.due,
            tags=tags,
        )
        return _emit(ok=True, status="added", data=item)
    if args.subcommand == "update":
        kwargs: dict[str, Any] = {}
        if args.status is not None:
            kwargs["status"] = args.status
        if args.priority is not None:
            kwargs["priority"] = args.priority
        if args.due is not None:
            kwargs["due_at"] = args.due
        if args.snooze_until is not None:
            kwargs["snooze_until"] = args.snooze_until
        if args.detail is not None:
            kwargs["detail"] = args.detail
        item = update_item(root, args.id, **kwargs)
        return _emit(ok=True, status="updated", data=item)
    items = list_items(root, status=args.status, kind=args.kind)
    return _emit(ok=True, status="ok", data={"items": items, "count": len(items)})


def _handle_radar(args: argparse.Namespace) -> int:
    ctx = _resolve_ctx(args)
    if args.subcommand == "refresh":
        res = radar.refresh_radar(
            ctx,
            scope=args.scope,
            repo=args.repo,
            include_screens=bool(args.with_screens),
            fetch_required_checks=not args.no_required_checks,
        )
        if res.get("status") == "busy":
            return _emit(
                ok=False,
                status="busy",
                data=res,
                warnings=res.get("warnings"),
                error=res.get("error") or res.get("reason") or "radar refresh busy",
                exit_code=EXIT_SKIP_BUSY,
            )
        ok = bool(res.get("ok", True))
        return _emit(
            ok=ok,
            status=str(res.get("status") or ("refreshed" if ok else "error")),
            data=res,
            warnings=res.get("warnings"),
            error=res.get("error"),
            exit_code=EXIT_OK if ok else EXIT_ERROR,
        )
    if args.subcommand == "ingest-linear":
        if args.file:
            with open(args.file, "r", encoding="utf-8") as fh:
                raw_text = fh.read()
        else:
            raw_text = sys.stdin.read()
        try:
            raw_items = json.loads(raw_text or "[]")
            res = radar.ingest_linear_items(ctx, raw_items, replace=bool(args.replace))
        except ValueError as exc:
            return _emit(ok=False, status="bad_args", error=str(exc), exit_code=EXIT_BAD_ARGS)
        return _emit(ok=bool(res.get("ok", True)), status="ingested", data=res, warnings=res.get("warnings"))
    res = radar.summarize_radar(ctx, mode=args.mode, max_chars=args.max_chars)
    return _emit(ok=bool(res.get("ok", True)), status="ok", data=res, warnings=res.get("warnings"))


def _handle_pr(args: argparse.Namespace) -> int:
    ctx = _resolve_ctx(args)
    if args.subcommand == "list-comments":
        items = pr_comments.list_pr_comments(ctx.state_dir, status=args.status, pr_url=args.pr_url)
        return _emit(ok=True, status="ok", data={"comments": items, "count": len(items)})
    if args.subcommand == "mark-comment":
        res = pr_comments.mark_comment_state(
            ctx.state_dir,
            args.id,
            args.status,
            note=args.note or "",
            expected_fingerprint=args.expected_fingerprint,
        )
        ok = bool(res.get("ok", True))
        return _emit(
            ok=ok,
            status="updated" if ok else "error",
            data=res,
            error=None if ok else (res.get("error") or res.get("reason")),
            exit_code=EXIT_OK if ok else EXIT_ERROR,
        )

    if args.subcommand == "reply-thread":
        res = reply_review_thread(args.thread_id, args.body, resolve=bool(args.resolve))
    else:
        res = reply_issue_comment(args.repo, args.pr, args.body)
    ok = bool(res.get("ok"))
    return _emit(
        ok=ok,
        status="replied" if ok else "error",
        data=res,
        error=res.get("error"),
        exit_code=EXIT_OK if ok else EXIT_ERROR,
    )


def _discover_worktrees_for_ctx(ctx: WorkbenchContext) -> dict[str, Any]:
    cfg = load_workbench_config(ctx.root) if ctx.has_workbench and ctx.root else default_workbench_config()
    git_cfg = cfg.get("git") if isinstance(cfg.get("git"), dict) else {}
    explicit_repos = [str(p) for p in (git_cfg.get("repos") or []) if isinstance(p, str) and p.strip()]
    repo_roots = [str(p) for p in (git_cfg.get("repoRoots") or []) if isinstance(p, str) and p.strip()]
    seed_dirs: list[str] = []
    seen: set[str] = set()
    for cand in (
        ctx.cwd,
        ctx.root,
        os.path.join(ctx.root, "worktrees") if ctx.root else None,
        git_cfg.get("worktreeBaseDir"),
    ):
        if isinstance(cand, str) and cand.strip():
            abs_c = os.path.abspath(os.path.expanduser(cand.strip()))
            if abs_c not in seen and os.path.isdir(abs_c):
                seen.add(abs_c)
                seed_dirs.append(abs_c)
    return discover_git_worktrees(
        seed_dirs=seed_dirs,
        repo_roots=repo_roots,
        explicit_repos=explicit_repos,
        links_state_dir=ctx.state_dir,
    )


def _handle_worktree(args: argparse.Namespace) -> int:
    ctx = _resolve_mail_ctx(args)
    if args.subcommand == "list":
        res = _discover_worktrees_for_ctx(ctx)
        ok = bool(res.get("ok", True))
        return _emit(
            ok=ok,
            status="ok" if ok else "error",
            data=res,
            warnings=res.get("warnings"),
            error=res.get("error"),
            exit_code=EXIT_OK if ok else EXIT_ERROR,
        )

    raw_wt = str(args.worktree or "").strip()
    resolved_wt_path: str | None = None
    if raw_wt.startswith("path:"):
        cand = os.path.abspath(os.path.expanduser(raw_wt[5:].strip()))
        if os.path.isdir(cand):
            resolved_wt_path = os.path.realpath(cand)
    elif raw_wt and os.path.isdir(os.path.expanduser(raw_wt)):
        resolved_wt_path = os.path.realpath(os.path.expanduser(raw_wt))

    if resolved_wt_path is None:
        disc = _discover_worktrees_for_ctx(ctx)
        matched_wt, wt_err = employee_dispatch._resolve_existing_worktree(
            raw_wt,
            disc.get("worktrees") or [],
        )
        wt_path_val = (matched_wt or {}).get("path") if isinstance(matched_wt, dict) else None
        if wt_err or not isinstance(wt_path_val, str) or not os.path.isdir(wt_path_val):
            return _emit(
                ok=False,
                status="bad_args",
                error=f"Unable to resolve existing worktree for {args.worktree!r}: {wt_err or 'worktree_not_found'}",
                exit_code=EXIT_BAD_ARGS,
            )
        resolved_wt_path = os.path.realpath(wt_path_val)

    if args.pr is not None:
        repo, num = parse_pr_spec(args.pr)
        pr_dict: dict[str, Any] = {"number": num}
        if repo:
            pr_dict["repo"] = repo
            raw_pr = args.pr.strip()
            pr_dict["url"] = (
                raw_pr
                if raw_pr.startswith(("http://", "https://"))
                else f"https://github.com/{repo}/pull/{num}"
            )
        res = set_worktree_link(ctx.state_dir, resolved_wt_path, pr=pr_dict)
        return _emit(ok=bool(res.get("ok", True)), status="linked", data=res, warnings=res.get("warnings"))

    if args.no_pr:
        res = set_worktree_link(ctx.state_dir, resolved_wt_path, no_pr=True)
        return _emit(ok=bool(res.get("ok", True)), status="linked", data=res, warnings=res.get("warnings"))

    res = set_worktree_link(ctx.state_dir, resolved_wt_path, clear=True)
    return _emit(ok=bool(res.get("ok", True)), status="cleared", data=res, warnings=res.get("warnings"))


def _handle_mail(args: argparse.Namespace) -> int:
    if args.subcommand == "endpoints":
        _require_secretary_caller()
        ctx = _resolve_mail_ctx(args)
        endpoints = list_endpoints(ctx.state_dir, include_retired=bool(args.include_retired))
        enriched: list[dict[str, Any]] = []
        for ep in endpoints:
            clean_ep = _sanitize_endpoint(ep) or {}
            addr = str(ep.get("address") or "")
            watcher = is_watcher_active(ctx.state_dir, addr) if addr else {"active": False}
            clean_ep["watcherActive"] = bool(watcher.get("active"))
            clean_ep["watcher"] = watcher
            enriched.append(clean_ep)
        sec_watcher = is_watcher_active(ctx.state_dir, SECRETARY_ACTOR)
        return _emit(
            ok=True,
            status="ok",
            data={
                "endpoints": enriched,
                "count": len(enriched),
                "secretaryWatcher": sec_watcher,
            },
        )

    ctx = _resolve_mail_ctx(args)
    conv_id = os.environ.get("ANTIGRAVITY_CONVERSATION_ID")
    caller = detect_caller_env(os.environ)
    _enforce_bound_coordinator_conv_id(ctx.state_dir, caller, conv_id)

    if args.subcommand == "send":
        if args.text_file is not None:
            if args.text_file == "-":
                text = sys.stdin.read()
            else:
                with open(os.path.expanduser(args.text_file), "r", encoding="utf-8") as fh:
                    text = fh.read()
        else:
            text = args.text

        grants = {
            "edit": bool(args.edit),
            "commit": bool(args.commit),
            "push": bool(args.push),
            "githubWrite": bool(args.github_write),
        }
        res = send_message(
            ctx.state_dir,
            to=args.to,
            text=text,
            task=args.task,
            grants=grants,
            idempotency_key=args.idempotency_key,
            caller_env=os.environ,
            caller_cwd=os.getcwd(),
            conversation_id=conv_id,
        )
        data: dict[str, Any] = dict(res)
        if isinstance(data.get("message"), dict):
            data["message"] = _sanitize_message(data["message"])
        warnings: list[str] = []

        if caller["role"] == "employee":
            if args.status:
                caller_addr = str(caller["id"])
                caller_ep = next(
                    (
                        ep
                        for ep in list_endpoints(ctx.state_dir, include_retired=False)
                        if ep.get("address") == caller_addr
                    ),
                    None,
                )
                emp_id = caller_ep.get("employeeId") if isinstance(caller_ep, dict) else None
                ledger_path = os.path.join(ctx.state_dir, LEDGER_FILE)
                if emp_id and ctx.has_workbench and ctx.root and os.path.isfile(ledger_path):
                    try:
                        emp_res = employee_dispatch.report_employee_status(
                            ctx,
                            str(emp_id),
                            args.status,
                            summary=text.strip()[:200],
                        )
                        data["employeeStatus"] = _sanitize_employee(emp_res)
                    except KeyError as exc:
                        warnings.append(str(exc))
        else:
            cfg = (
                load_workbench_config(ctx.root)
                if ctx.has_workbench and ctx.root
                else default_workbench_config()
            )
            target_addr = str(res["message"]["to"])
            watcher = is_watcher_active(ctx.state_dir, target_addr)
            data["watcherActive"] = bool(watcher.get("active"))
            if watcher.get("active"):
                data["deliveryMode"] = "mailbox_watcher"
            else:
                data["deliveryMode"] = "mailbox_pending"
                should_wake = bool(args.wake_rex) or bool(
                    (cfg.get("rex") or {}).get("fallbackWakeOnIdle", False)
                )
                if should_wake:
                    target_ep = next(
                        (
                            ep
                            for ep in list_endpoints(ctx.state_dir, include_retired=False)
                            if ep.get("address") == target_addr
                        ),
                        None,
                    )
                    block_id = target_ep.get("rexBlockId") if isinstance(target_ep, dict) else None
                    if isinstance(block_id, str) and block_id.strip():
                        agy_state = collect_agy_state()
                        wake_res = wake_idle_rex_block(
                            block_id.strip(),
                            FIXED_REX_WAKE_MESSAGE,
                            session=target_ep.get("rexSession") if isinstance(target_ep, dict) else None,
                            expected_worktree_path=target_ep.get("worktreePath"),
                            agy_state=agy_state,
                        )
                        data["rexWake"] = wake_res
                        if wake_res.get("ok"):
                            data["deliveryMode"] = "mailbox_rex_fallback_wake"

        return _emit(ok=True, status="sent", data=data, warnings=warnings)

    if args.subcommand == "claim":
        res = claim_messages(
            ctx.state_dir,
            caller_env=os.environ,
            caller_cwd=os.getcwd(),
            conversation_id=conv_id,
        )
        safe_res = dict(res)
        if isinstance(safe_res.get("messages"), list):
            safe_res["messages"] = [
                _sanitize_message(m) if isinstance(m, dict) else m
                for m in safe_res["messages"]
            ]
        return _emit(ok=True, status="ok", data=safe_res)

    if args.subcommand == "inbox":
        res = list_inbox(
            ctx.state_dir,
            with_actor=args.with_actor,
            include_claimed=not bool(args.unclaimed_only),
            limit=args.limit,
            caller_env=os.environ,
            caller_cwd=os.getcwd(),
            conversation_id=conv_id,
        )
        safe_res = dict(res)
        if isinstance(safe_res.get("messages"), list):
            safe_res["messages"] = [
                _sanitize_message(m) if isinstance(m, dict) else m
                for m in safe_res["messages"]
            ]
        return _emit(ok=True, status="ok", data=safe_res)

    # watch
    res = watch_mailbox(
        ctx.state_dir,
        timeout_seconds=args.timeout,
        poll_interval=args.poll_interval,
        caller_env=os.environ,
        caller_cwd=os.getcwd(),
        conversation_id=conv_id,
    )
    safe_data: dict[str, Any] = {
        "status": str(res.get("status") or "ok"),
    }
    if "pendingCount" in res:
        safe_data["pendingCount"] = int(res["pendingCount"])
    if "newlyNotifiedCount" in res:
        safe_data["newlyNotifiedCount"] = int(res["newlyNotifiedCount"])
    return _emit(ok=bool(res.get("ok", True)), status=safe_data["status"], data=safe_data)


def _handle_employee(args: argparse.Namespace) -> int:
    if args.subcommand == "screen":
        warnings: list[str] = []
        block_id = args.block or args.terminal
        if args.terminal and not args.block:
            warnings.append("--terminal is deprecated; use --block <BLOCK_ID> instead.")
        if isinstance(block_id, str) and block_id.startswith("term_"):
            msg = (
                f"Legacy Orca terminal handle {block_id!r} is no longer supported; "
                "migrate to a Rex block ID (e.g. 'block:...') and pass via --block."
            )
            warnings.append(msg)
            return _emit(
                ok=False,
                status="bad_args",
                data={"blockId": block_id, "terminal": block_id, "legacyHandle": True},
                warnings=warnings,
                error=msg,
                exit_code=EXIT_BAD_ARGS,
            )
        res = read_terminal_screen_tail(block_id, lines=args.lines, session=args.session)
        ok = bool(res.get("ok"))
        return _emit(
            ok=ok,
            status="ok" if ok else "error",
            data=res,
            warnings=warnings,
            error=res.get("error"),
            exit_code=EXIT_OK if ok else EXIT_ERROR,
        )

    if args.subcommand == "retire":
        _require_secretary_caller()
        ctx = _resolve_ctx(args)
        retire_res = retire_endpoint(ctx.state_dir, args.target, reason=args.reason)
        ep = retire_res.get("endpoint") if isinstance(retire_res.get("endpoint"), dict) else {}
        synced_emp: dict[str, Any] | None = None
        if ctx.has_workbench and ctx.root:
            emps = list_employees(ctx.root)
            ep_emp_id = ep.get("employeeId")
            ep_addr = ep.get("address")
            matching = [
                e
                for e in emps
                if (ep_emp_id and e.get("id") == ep_emp_id)
                or (ep_addr and e.get("mailAddress") == ep_addr)
                or e.get("id") == args.target
            ]
            active_matches = [
                e for e in matching if e.get("status") not in EMPLOYEE_TERMINAL_STATUSES
            ]
            canceled_emps: list[dict[str, Any]] = []
            for matched in active_matches:
                canceled_emps.append(
                    upsert_employee(
                        ctx.root,
                        emp_id=str(matched["id"]),
                        status="canceled",
                        last_progress=f"retired ({args.reason})",
                    )
                )
            if canceled_emps:
                synced_emp = next(
                    (
                        e
                        for e in reversed(canceled_emps)
                        if (ep_emp_id and e.get("id") == ep_emp_id) or e.get("id") == args.target
                    ),
                    canceled_emps[-1],
                )
            elif matching:
                synced_emp = dict(
                    next(
                        (
                            e
                            for e in reversed(matching)
                            if (ep_emp_id and e.get("id") == ep_emp_id) or e.get("id") == args.target
                        ),
                        matching[-1],
                    )
                )
        returned = [_sanitize_message(m) for m in (retire_res.get("returnedMessages") or []) if isinstance(m, dict)]
        return _emit(
            ok=True,
            status="retired",
            data={
                "endpoint": _sanitize_endpoint(ep),
                "returnedMessages": returned,
                "returnedCount": len(returned),
                "alreadyRetired": bool(retire_res.get("alreadyRetired")),
                "employee": _sanitize_employee(synced_emp),
            },
        )

    ctx = _resolve_ctx(args)

    root = require_workbench(ctx)
    if args.subcommand == "list":
        emps = [_sanitize_employee(e) for e in list_employees(root, status=args.status)]
        return _emit(ok=True, status="ok", data={"employees": emps, "count": len(emps)})
    emp = employee_dispatch.report_employee_status(
        ctx,
        args.id,
        args.status,
        summary=args.summary or "",
    )
    return _emit(ok=True, status="reported", data=_sanitize_employee(emp))


def build_parser() -> argparse.ArgumentParser:
    parser = _JsonArgumentParser(prog="secretaryctl.py", description="Secretary workbench CLI")
    sub = parser.add_subparsers(dest="group", required=True)

    # brief
    p_brief = sub.add_parser("brief")
    p_brief.add_argument("--workbench", default=None)
    p_brief.add_argument("--scope", default="involves", choices=("involves", "author", "review-requested"))
    p_brief.add_argument("--repo", default=None)
    p_brief.add_argument("--with-screens", action="store_true")
    p_brief.add_argument("--no-required-checks", action="store_true")
    p_brief.add_argument("--format", default="markdown", choices=("markdown", "json"))

    # dispatch
    p_disp = sub.add_parser("dispatch")
    p_disp.add_argument("--pr", default=None)
    p_disp.add_argument("--worktree", default=None)
    p_disp.add_argument("--new-worktree", action="store_true")
    p_disp.add_argument("--name", default=None)
    p_disp.add_argument("--repo", default=None)
    p_disp.add_argument("--branch", default=None)
    p_disp.add_argument(
        "--task",
        default="custom",
        choices=("check-comments", "review-pr", "fix-ci", "fix-conflict", "create-pr", "custom"),
    )
    p_disp.add_argument("--title", default=None)
    p_disp.add_argument("--instruction", default="")
    p_disp.add_argument("--instruction-file", default=None)
    p_disp.add_argument("--thread-id", action="append", default=None)
    p_disp.add_argument("--comment-id", action="append", default=None)
    p_disp.add_argument("--base-branch", default=None)
    p_disp.add_argument("--scope", default="involves", choices=("involves", "author", "review-requested"))
    p_disp.add_argument("--agent", default="antigravity", choices=("antigravity", "agy", "codex", "claude"))
    p_disp.add_argument("--read-only", action="store_true")
    p_disp.add_argument("--edit", action=argparse.BooleanOptionalAction, default=None)
    p_disp.add_argument("--commit", action=argparse.BooleanOptionalAction, default=None)
    p_disp.add_argument("--push", action=argparse.BooleanOptionalAction, default=None)
    p_disp.add_argument("--github-write", action=argparse.BooleanOptionalAction, default=None)
    p_disp.add_argument("--queue", action="store_true")
    p_disp.add_argument("--wake-rex", action="store_true")
    p_disp.add_argument("--rex-session", default=None)
    p_disp.add_argument("--workbench", default=None)
    p_disp.add_argument("--dry-run", action="store_true")
    p_disp.add_argument("--format", default="json", choices=("json", "markdown"))

    # workbench
    p_wb = sub.add_parser("workbench")
    s_wb = p_wb.add_subparsers(dest="subcommand", required=True)
    p_wb_init = s_wb.add_parser("init")
    p_wb_init.add_argument("--workbench", default=None)
    p_wb_init.add_argument("--force", action="store_true")

    # config
    p_cfg = sub.add_parser("config")
    s_cfg = p_cfg.add_subparsers(dest="subcommand", required=True)
    p_cfg_show = s_cfg.add_parser("show")
    p_cfg_show.add_argument("--workbench", default=None)
    p_cfg_set = s_cfg.add_parser("set")
    p_cfg_set.add_argument("--workbench", default=None)
    for opt in ("--rex", "--orca", "--mailbox", "--github", "--linear", "--pr-comments"):
        p_cfg_set.add_argument(opt, choices=("on", "off"), default=None)
    p_cfg_set.add_argument("--rex-session", default=None)
    p_cfg_set.add_argument("--rex-fallback-wake", choices=("on", "off"), default=None)
    p_cfg_set.add_argument("--agy-args", action="append", default=None)
    p_cfg_set.add_argument("--add-repo-root", action="append", default=None)
    p_cfg_set.add_argument("--remove-repo-root", action="append", default=None)
    p_cfg_set.add_argument("--add-repo", action="append", default=None)
    p_cfg_set.add_argument("--remove-repo", action="append", default=None)
    p_cfg_set.add_argument("--worktree-base", default=None)
    p_cfg_set.add_argument("--archive-days", type=int, default=None)
    p_cfg_set.add_argument("--linear-team", default=None)
    p_cfg_set.add_argument("--linear-project", default=None)

    # item
    p_item = sub.add_parser("item")
    s_item = p_item.add_subparsers(dest="subcommand", required=True)
    p_item_add = s_item.add_parser("add")
    p_item_add.add_argument("--workbench", default=None)
    p_item_add.add_argument("--kind", required=True, choices=("todo", "reminder", "followup", "decision"))
    p_item_add.add_argument("--title", required=True)
    p_item_add.add_argument("--detail", default="")
    p_item_add.add_argument("--priority", default="normal", choices=("urgent", "normal", "low"))
    p_item_add.add_argument("--due", default=None)
    p_item_add.add_argument("--tags", default=None)

    p_item_upd = s_item.add_parser("update")
    p_item_upd.add_argument("--workbench", default=None)
    p_item_upd.add_argument("--id", required=True)
    p_item_upd.add_argument("--status", default=None)
    p_item_upd.add_argument("--priority", default=None)
    p_item_upd.add_argument("--due", default=None)
    p_item_upd.add_argument("--snooze-until", default=None)
    p_item_upd.add_argument("--detail", default=None)

    p_item_list = s_item.add_parser("list")
    p_item_list.add_argument("--workbench", default=None)
    p_item_list.add_argument("--status", default=None)
    p_item_list.add_argument("--kind", default=None)

    # inbox & tidy
    p_inbox = sub.add_parser("inbox")
    s_inbox = p_inbox.add_subparsers(dest="subcommand", required=True)
    p_arch = s_inbox.add_parser("archive")
    p_arch.add_argument("--workbench", default=None)
    p_arch.add_argument("--file", required=True)
    p_arch.add_argument("--dest", default="archive", choices=("archive", "notes"))

    p_tidy = sub.add_parser("tidy")
    p_tidy.add_argument("--workbench", default=None)

    # radar
    p_rad = sub.add_parser("radar")
    s_rad = p_rad.add_subparsers(dest="subcommand", required=True)
    p_rad_ref = s_rad.add_parser("refresh")
    p_rad_ref.add_argument("--workbench", default=None)
    p_rad_ref.add_argument("--scope", default="involves", choices=("involves", "author", "review-requested"))
    p_rad_ref.add_argument("--repo", default=None)
    p_rad_ref.add_argument("--with-screens", action="store_true")
    p_rad_ref.add_argument("--no-required-checks", action="store_true")

    p_rad_ing = s_rad.add_parser("ingest-linear")
    p_rad_ing.add_argument("--workbench", default=None)
    ing_src = p_rad_ing.add_mutually_exclusive_group(required=True)
    ing_src.add_argument("--stdin", action="store_true")
    ing_src.add_argument("--file", default=None)
    p_rad_ing.add_argument("--replace", action="store_true")

    p_rad_sum = s_rad.add_parser("summary")
    p_rad_sum.add_argument("--workbench", default=None)
    p_rad_sum.add_argument("--mode", default="delta", choices=("delta", "brief"))
    p_rad_sum.add_argument("--max-chars", type=int, default=4000)

    # pr
    p_pr = sub.add_parser("pr")
    s_pr = p_pr.add_subparsers(dest="subcommand", required=True)
    p_pr_lc = s_pr.add_parser("list-comments")
    p_pr_lc.add_argument("--workbench", default=None)
    p_pr_lc.add_argument("--status", default=None)
    p_pr_lc.add_argument("--pr-url", default=None)

    p_pr_mc = s_pr.add_parser("mark-comment")
    p_pr_mc.add_argument("--workbench", default=None)
    p_pr_mc.add_argument("--id", required=True)
    p_pr_mc.add_argument("--status", required=True)
    p_pr_mc.add_argument("--note", default="")
    p_pr_mc.add_argument("--expected-fingerprint", default=None)

    p_pr_rt = s_pr.add_parser("reply-thread")
    p_pr_rt.add_argument("--workbench", default=None)
    p_pr_rt.add_argument("--thread-id", required=True)
    p_pr_rt.add_argument("--body", required=True)
    p_pr_rt.add_argument("--resolve", action="store_true")

    p_pr_rc = s_pr.add_parser("reply-comment")
    p_pr_rc.add_argument("--workbench", default=None)
    p_pr_rc.add_argument("--repo", required=True)
    p_pr_rc.add_argument("--pr", type=int, required=True)
    p_pr_rc.add_argument("--body", required=True)

    # worktree
    p_wt = sub.add_parser("worktree")
    s_wt = p_wt.add_subparsers(dest="subcommand", required=True)
    p_wt_ls = s_wt.add_parser("list")
    p_wt_ls.add_argument("--workbench", default=None)

    p_wt_link = s_wt.add_parser("link")
    p_wt_link.add_argument("--workbench", default=None)
    p_wt_link.add_argument("--worktree", required=True)
    wt_link_grp = p_wt_link.add_mutually_exclusive_group(required=True)
    wt_link_grp.add_argument("--pr", default=None)
    wt_link_grp.add_argument("--no-pr", action="store_true")
    wt_link_grp.add_argument("--clear", action="store_true")

    # mail
    p_mail = sub.add_parser("mail")
    s_mail = p_mail.add_subparsers(dest="subcommand", required=True)

    p_mail_send = s_mail.add_parser("send")
    p_mail_send.add_argument("--workbench", default=None)
    p_mail_send.add_argument("--to", required=True)
    mail_body_grp = p_mail_send.add_mutually_exclusive_group(required=True)
    mail_body_grp.add_argument("--text", default=None)
    mail_body_grp.add_argument("--text-file", default=None)
    p_mail_send.add_argument("--task", default="custom")
    p_mail_send.add_argument("--edit", action="store_true")
    p_mail_send.add_argument("--commit", action="store_true")
    p_mail_send.add_argument("--push", action="store_true")
    p_mail_send.add_argument("--github-write", action="store_true")
    p_mail_send.add_argument("--idempotency-key", default=None)
    p_mail_send.add_argument("--wake-rex", action="store_true")
    p_mail_send.add_argument(
        "--status",
        default=None,
        choices=("working", "waiting_review", "needs_human", "done"),
    )

    p_mail_claim = s_mail.add_parser("claim")
    p_mail_claim.add_argument("--workbench", default=None)

    p_mail_inbox = s_mail.add_parser("inbox")
    p_mail_inbox.add_argument("--workbench", default=None)
    p_mail_inbox.add_argument("--with", dest="with_actor", default=None)
    p_mail_inbox.add_argument("--unclaimed-only", action="store_true")
    p_mail_inbox.add_argument("--limit", type=int, default=50)

    p_mail_watch = s_mail.add_parser("watch")
    p_mail_watch.add_argument("--workbench", default=None)
    p_mail_watch.add_argument("--timeout", type=float, default=None)
    p_mail_watch.add_argument("--poll-interval", type=float, default=1.0)

    p_mail_eps = s_mail.add_parser("endpoints")
    p_mail_eps.add_argument("--workbench", default=None)
    p_mail_eps.add_argument("--include-retired", action="store_true")

    # employee
    p_emp = sub.add_parser("employee")
    s_emp = p_emp.add_subparsers(dest="subcommand", required=True)
    p_emp_ls = s_emp.add_parser("list")
    p_emp_ls.add_argument("--workbench", default=None)
    p_emp_ls.add_argument("--status", default=None)

    p_emp_rp = s_emp.add_parser("report")
    p_emp_rp.add_argument("--workbench", default=None)
    p_emp_rp.add_argument("--id", required=True)
    p_emp_rp.add_argument("--status", required=True, choices=("done", "blocked", "needs_human", "working", "waiting_review"))
    p_emp_rp.add_argument("--summary", default="")

    p_emp_sc = s_emp.add_parser("screen")
    p_emp_sc.add_argument("--workbench", default=None)
    emp_sc_grp = p_emp_sc.add_mutually_exclusive_group(required=True)
    emp_sc_grp.add_argument("--block", default=None)
    emp_sc_grp.add_argument("--terminal", default=None)
    p_emp_sc.add_argument("--lines", type=int, default=40)
    p_emp_sc.add_argument("--session", default=None)

    p_emp_ret = s_emp.add_parser("retire")
    p_emp_ret.add_argument("--workbench", default=None)
    p_emp_ret.add_argument("--target", required=True)
    p_emp_ret.add_argument("--reason", default="retired")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0)
    except ValueError as exc:
        return _emit(ok=False, status="bad_args", error=str(exc), exit_code=EXIT_BAD_ARGS)

    try:
        if args.group == "brief":
            return _handle_brief(args)
        if args.group == "dispatch":
            return _handle_dispatch(args)
        if args.group == "workbench":
            return _handle_workbench(args)
        if args.group == "config":
            return _handle_config(args)
        if args.group == "item":
            return _handle_item(args)
        if args.group == "inbox":
            root = require_workbench(_resolve_ctx(args))
            res = archive_inbox_file(root, args.file, dest_subdir=args.dest)
            return _emit(ok=True, status="archived", data=res)
        if args.group == "tidy":
            root = require_workbench(_resolve_ctx(args))
            res = tidy_workbench(root)
            return _emit(ok=True, status="tidied", data=res, warnings=res.get("warnings"))
        if args.group == "radar":
            return _handle_radar(args)
        if args.group == "pr":
            return _handle_pr(args)
        if args.group == "worktree":
            return _handle_worktree(args)
        if args.group == "mail":
            return _handle_mail(args)
        if args.group == "employee":
            return _handle_employee(args)
        return _emit(ok=False, status="bad_args", error=f"Unknown group: {args.group}", exit_code=EXIT_BAD_ARGS)
    except WorkbenchValidationError as exc:
        return _emit(
            ok=False,
            status="needs_human",
            data={"code": exc.code, **exc.details},
            error=str(exc),
            exit_code=EXIT_NEEDS_HUMAN,
        )
    except MailboxNotFoundError as exc:
        return _emit(ok=False, status="not_found", error=str(exc), exit_code=EXIT_BAD_ARGS)
    except MailboxAuthError as exc:
        return _emit(ok=False, status="auth_error", error=str(exc), exit_code=EXIT_ERROR)
    except MailboxConflictError as exc:
        return _emit(ok=False, status="conflict", error=str(exc), exit_code=EXIT_ERROR)
    except MailboxCorruptError as exc:
        return _emit(ok=False, status="corrupt", error=str(exc), exit_code=EXIT_ERROR)
    except MailboxError as exc:
        return _emit(ok=False, status="error", error=str(exc), exit_code=EXIT_ERROR)
    except (ValueError, KeyError, FileNotFoundError, json.JSONDecodeError) as exc:
        return _emit(ok=False, status="bad_args", error=str(exc), exit_code=EXIT_BAD_ARGS)
    except Exception as exc:  # pragma: no cover
        return _emit(ok=False, status="error", error=str(exc), exit_code=EXIT_ERROR)


if __name__ == "__main__":
    raise SystemExit(main())
