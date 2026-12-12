#!/usr/bin/env python3
"""Unified JSON/Markdown CLI entrypoint for secretary workbench, radar, PR, and employee dispatch."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import employee_dispatch  # noqa: E402
import pr_comments  # noqa: E402
import radar  # noqa: E402
from employee_dispatch import (  # noqa: E402
    EXIT_BAD_ARGS,
    EXIT_ERROR,
    EXIT_NEEDS_HUMAN,
    EXIT_OK,
    EXIT_SKIP_BUSY,
)
from github_pr import reply_issue_comment, reply_review_thread  # noqa: E402
from orca_runtime import read_terminal_screen_tail  # noqa: E402
from state_store import load_json_safe  # noqa: E402
from workbench import (  # noqa: E402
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
    require_workbench,
    resolve_workbench,
    tidy_workbench,
    update_item,
    update_workbench_config,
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
    ctx = _resolve_ctx(args)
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
    )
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
            cfg, warns = load_json_safe(
                os.path.join(ctx.root, SECRETARY_DIR, WORKBENCH_CONFIG),
                default_workbench_config,
            )
        else:
            cfg, warns = default_workbench_config(), []
        data = {
            **cfg,
            "hasWorkbench": ctx.has_workbench,
            "root": ctx.root,
            "stateDir": ctx.state_dir,
        }
        return _emit(ok=True, status="ok", data=data, warnings=warns)

    root = require_workbench(ctx)
    patch: dict[str, Any] = {}
    caps: dict[str, bool] = {}
    for flag, key in (("orca", "orca"), ("github", "github"), ("linear", "linear"), ("pr_comments", "prComments")):
        val = getattr(args, flag)
        if val is not None:
            caps[key] = val == "on"
    if caps:
        patch["capabilities"] = caps
    if args.archive_days is not None:
        patch["archiveAfterDays"] = args.archive_days
    lin: dict[str, Any] = {}
    if args.linear_team is not None:
        lin["team"] = args.linear_team
    if args.linear_project is not None:
        lin["project"] = args.linear_project
    if lin:
        patch["linear"] = lin
    cfg = update_workbench_config(root, patch)
    return _emit(ok=True, status="updated", data=cfg)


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


def _handle_employee(args: argparse.Namespace) -> int:
    if args.subcommand == "screen":
        res = read_terminal_screen_tail(args.terminal, lines=args.lines)
        ok = bool(res.get("ok"))
        return _emit(
            ok=ok,
            status="ok" if ok else "error",
            data=res,
            error=res.get("error"),
            exit_code=EXIT_OK if ok else EXIT_ERROR,
        )

    ctx = _resolve_ctx(args)
    root = require_workbench(ctx)
    if args.subcommand == "list":
        emps = list_employees(root, status=args.status)
        return _emit(ok=True, status="ok", data={"employees": emps, "count": len(emps)})
    emp = employee_dispatch.report_employee_status(
        ctx,
        args.id,
        args.status,
        summary=args.summary or "",
    )
    return _emit(ok=True, status="reported", data=emp)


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
    p_disp.add_argument("--agent", default="antigravity", choices=("antigravity", "codex", "claude"))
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
    for opt in ("--orca", "--github", "--linear", "--pr-comments"):
        p_cfg_set.add_argument(opt, choices=("on", "off"), default=None)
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
    p_emp_sc.add_argument("--terminal", required=True)
    p_emp_sc.add_argument("--lines", type=int, default=40)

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
    except (ValueError, KeyError, FileNotFoundError, json.JSONDecodeError) as exc:
        return _emit(ok=False, status="bad_args", error=str(exc), exit_code=EXIT_BAD_ARGS)
    except Exception as exc:  # pragma: no cover
        return _emit(ok=False, status="error", error=str(exc), exit_code=EXIT_ERROR)


if __name__ == "__main__":
    raise SystemExit(main())
