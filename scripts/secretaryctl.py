#!/usr/bin/env python3
"""Unified JSON CLI entrypoint for secretary workbench, radar, PR, and employee dispatch."""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from employee_dispatch import (  # noqa: E402
    EXIT_BAD_ARGS,
    EXIT_ERROR,
    EXIT_NEEDS_HUMAN,
    EXIT_OK,
    EXIT_SKIP_BUSY,
    dispatch_employee,
    report_employee_status,
)
from github_pr import reply_issue_comment, reply_review_thread  # noqa: E402
from orca_runtime import read_terminal_screen_tail  # noqa: E402
from state_store import load_json_safe  # noqa: E402
from workbench import (  # noqa: E402
    LEDGER_FILE,
    SECRETARY_DIR,
    WORKBENCH_CONFIG,
    WorkbenchValidationError,
    add_item,
    archive_inbox_file,
    default_workbench_config,
    init_workbench,
    list_employees,
    list_items,
    render_views,
    tidy_workbench,
    update_item,
    update_workbench_config,
)

_UNSET = object()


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


def _sec_file(root: str, filename: str) -> str:
    return os.path.join(os.path.abspath(root), SECRETARY_DIR, filename)


def _handle_session(args: argparse.Namespace) -> int:
    root = os.path.abspath(args.workbench)
    if args.subcommand == "enter":
        res = init_workbench(root, allow_force=bool(args.force))
        return _emit(ok=True, status="entered", data=res, warnings=res.get("warnings"))

    ledger, warns = load_json_safe(_sec_file(root, LEDGER_FILE), lambda: {"items": [], "employees": [], "lastTidyAt": None})
    if args.subcommand == "exit":
        last_tidy = ledger.get("lastTidyAt")
        last_tidy_mode = ledger.get("lastTidyMode")
        items = ledger.get("items") or []
        emps = ledger.get("employees") or []
        needs_human = sum(1 for e in emps if e.get("status") == "needs_human") + sum(
            1 for i in items if i.get("kind") == "decision" and i.get("status") == "open"
        )
        tidied = bool(last_tidy) and last_tidy_mode == "exit"
        data = {
            "root": root,
            "tidied": tidied,
            "lastTidyAt": last_tidy,
            "lastTidyMode": last_tidy_mode,
            "needsHumanCount": needs_human,
            "openItemsCount": sum(1 for i in items if i.get("status") == "open"),
            "activeEmployeesCount": sum(1 for e in emps if e.get("status") not in ("done", "canceled")),
        }
        if not tidied:
            return _emit(
                ok=False,
                status="needs_tidy",
                data=data,
                warnings=warns,
                error="Exit requires running `tidy --mode exit` first.",
                exit_code=EXIT_NEEDS_HUMAN,
            )
        return _emit(ok=True, status="exited", data=data, warnings=warns, exit_code=EXIT_OK)

    cfg, cfg_warns = load_json_safe(_sec_file(root, WORKBENCH_CONFIG), default_workbench_config)
    data = {
        "root": root,
        "config": cfg,
        "lastTidyAt": ledger.get("lastTidyAt"),
        "lastTidyMode": ledger.get("lastTidyMode"),
        "itemCount": len(ledger.get("items") or []),
        "employeeCount": len(ledger.get("employees") or []),
    }
    return _emit(ok=True, status="ok", data=data, warnings=[*cfg_warns, *warns])


def _handle_config(args: argparse.Namespace) -> int:
    root = os.path.abspath(args.workbench)
    if args.subcommand == "show":
        cfg, warns = load_json_safe(_sec_file(root, WORKBENCH_CONFIG), default_workbench_config)
        return _emit(ok=True, status="ok", data=cfg, warnings=warns)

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
    root = os.path.abspath(args.workbench)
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
        render_views(root)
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
        render_views(root)
        return _emit(ok=True, status="updated", data=item)
    items = list_items(root, status=args.status, kind=args.kind)
    return _emit(ok=True, status="ok", data={"items": items, "count": len(items)})


def _handle_radar(args: argparse.Namespace) -> int:
    import radar  # noqa: E402

    root = os.path.abspath(args.workbench)
    if args.subcommand == "refresh":
        res = radar.refresh_radar(root, scope=args.scope, include_screens=bool(args.with_screens))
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
            try:
                res = radar.ingest_linear_items(root, raw_items, replace=bool(args.replace))
            except TypeError:
                if args.replace:
                    raise
                res = radar.ingest_linear_items(root, raw_items)
        except ValueError as exc:
            return _emit(ok=False, status="bad_args", error=str(exc), exit_code=EXIT_BAD_ARGS)
        return _emit(ok=bool(res.get("ok", True)), status="ingested", data=res, warnings=res.get("warnings"))
    res = radar.summarize_radar(root, mode=args.mode, max_chars=args.max_chars)
    return _emit(ok=bool(res.get("ok", True)), status="ok", data=res, warnings=res.get("warnings"))


def _handle_pr(args: argparse.Namespace) -> int:
    if args.subcommand in ("list-comments", "mark-comment"):
        import pr_comments  # noqa: E402

        root = os.path.abspath(args.workbench)
        if args.subcommand == "list-comments":
            items = pr_comments.list_pr_comments(root, status=args.status, pr_url=args.pr_url)
            return _emit(ok=True, status="ok", data={"comments": items, "count": len(items)})
        res = pr_comments.mark_comment_state(
            root,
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
    if args.subcommand == "list":
        emps = list_employees(os.path.abspath(args.workbench), status=args.status)
        return _emit(ok=True, status="ok", data={"employees": emps, "count": len(emps)})
    if args.subcommand == "dispatch":
        res = dispatch_employee(
            args.workbench,
            title=args.title,
            task_brief=args.brief,
            agent=args.agent,
            worktree=args.worktree,
            worktree_name=args.name,
            repo=args.repo,
            branch=args.branch,
            new_worktree=bool(args.new_worktree),
            execute=bool(args.execute),
        )
        return _emit(
            ok=bool(res.get("ok")),
            status=str(res.get("status") or "error"),
            data=res,
            warnings=res.get("warnings"),
            error=res.get("error"),
            exit_code=int(res.get("exitCode", EXIT_ERROR)),
        )
    if args.subcommand == "report":
        emp = report_employee_status(args.workbench, args.id, args.status, summary=args.summary or "")
        return _emit(ok=True, status="reported", data=emp)
    res = read_terminal_screen_tail(args.terminal, lines=args.lines)
    ok = bool(res.get("ok"))
    return _emit(
        ok=ok,
        status="ok" if ok else "error",
        data=res,
        error=res.get("error"),
        exit_code=EXIT_OK if ok else EXIT_ERROR,
    )


def build_parser() -> argparse.ArgumentParser:
    parser = _JsonArgumentParser(prog="secretaryctl.py", description="Secretary workbench CLI")
    sub = parser.add_subparsers(dest="group", required=True)

    # session
    p_sess = sub.add_parser("session")
    s_sess = p_sess.add_subparsers(dest="subcommand", required=True)
    for name in ("enter", "exit", "status"):
        sp = s_sess.add_parser(name)
        sp.add_argument("--workbench", required=True)
        if name == "enter":
            sp.add_argument("--force", action="store_true")

    # config
    p_cfg = sub.add_parser("config")
    s_cfg = p_cfg.add_subparsers(dest="subcommand", required=True)
    p_cfg_show = s_cfg.add_parser("show")
    p_cfg_show.add_argument("--workbench", required=True)
    p_cfg_set = s_cfg.add_parser("set")
    p_cfg_set.add_argument("--workbench", required=True)
    for opt in ("--orca", "--github", "--linear", "--pr-comments"):
        p_cfg_set.add_argument(opt, choices=("on", "off"), default=None)
    p_cfg_set.add_argument("--archive-days", type=int, default=None)
    p_cfg_set.add_argument("--linear-team", default=None)
    p_cfg_set.add_argument("--linear-project", default=None)

    # item
    p_item = sub.add_parser("item")
    s_item = p_item.add_subparsers(dest="subcommand", required=True)
    p_item_add = s_item.add_parser("add")
    p_item_add.add_argument("--workbench", required=True)
    p_item_add.add_argument("--kind", required=True, choices=("todo", "reminder", "followup", "decision"))
    p_item_add.add_argument("--title", required=True)
    p_item_add.add_argument("--detail", default="")
    p_item_add.add_argument("--priority", default="normal", choices=("urgent", "normal", "low"))
    p_item_add.add_argument("--due", default=None)
    p_item_add.add_argument("--tags", default=None)

    p_item_upd = s_item.add_parser("update")
    p_item_upd.add_argument("--workbench", required=True)
    p_item_upd.add_argument("--id", required=True)
    p_item_upd.add_argument("--status", default=None)
    p_item_upd.add_argument("--priority", default=None)
    p_item_upd.add_argument("--due", default=None)
    p_item_upd.add_argument("--snooze-until", default=None)
    p_item_upd.add_argument("--detail", default=None)

    p_item_list = s_item.add_parser("list")
    p_item_list.add_argument("--workbench", required=True)
    p_item_list.add_argument("--status", default=None)
    p_item_list.add_argument("--kind", default=None)

    # inbox & tidy
    p_inbox = sub.add_parser("inbox")
    s_inbox = p_inbox.add_subparsers(dest="subcommand", required=True)
    p_arch = s_inbox.add_parser("archive")
    p_arch.add_argument("--workbench", required=True)
    p_arch.add_argument("--file", required=True)
    p_arch.add_argument("--dest", default="archive", choices=("archive", "notes"))

    p_tidy = sub.add_parser("tidy")
    p_tidy.add_argument("--workbench", required=True)
    p_tidy.add_argument("--mode", required=True, choices=("enter", "periodic", "exit"))

    # radar
    p_rad = sub.add_parser("radar")
    s_rad = p_rad.add_subparsers(dest="subcommand", required=True)
    p_rad_ref = s_rad.add_parser("refresh")
    p_rad_ref.add_argument("--workbench", required=True)
    p_rad_ref.add_argument("--scope", default="involves", choices=("involves", "author", "review-requested"))
    p_rad_ref.add_argument("--with-screens", action="store_true")

    p_rad_ing = s_rad.add_parser("ingest-linear")
    p_rad_ing.add_argument("--workbench", required=True)
    ing_src = p_rad_ing.add_mutually_exclusive_group(required=True)
    ing_src.add_argument("--stdin", action="store_true")
    ing_src.add_argument("--file", default=None)
    p_rad_ing.add_argument("--replace", action="store_true")

    p_rad_sum = s_rad.add_parser("summary")
    p_rad_sum.add_argument("--workbench", required=True)
    p_rad_sum.add_argument("--mode", default="delta", choices=("delta", "brief"))
    p_rad_sum.add_argument("--max-chars", type=int, default=4000)

    # pr
    p_pr = sub.add_parser("pr")
    s_pr = p_pr.add_subparsers(dest="subcommand", required=True)
    p_pr_lc = s_pr.add_parser("list-comments")
    p_pr_lc.add_argument("--workbench", required=True)
    p_pr_lc.add_argument("--status", default=None)
    p_pr_lc.add_argument("--pr-url", default=None)

    p_pr_mc = s_pr.add_parser("mark-comment")
    p_pr_mc.add_argument("--workbench", required=True)
    p_pr_mc.add_argument("--id", required=True)
    p_pr_mc.add_argument("--status", required=True)
    p_pr_mc.add_argument("--note", default="")
    p_pr_mc.add_argument("--expected-fingerprint", default=None)

    p_pr_rt = s_pr.add_parser("reply-thread")
    p_pr_rt.add_argument("--thread-id", required=True)
    p_pr_rt.add_argument("--body", required=True)
    p_pr_rt.add_argument("--resolve", action="store_true")

    p_pr_rc = s_pr.add_parser("reply-comment")
    p_pr_rc.add_argument("--repo", required=True)
    p_pr_rc.add_argument("--pr", type=int, required=True)
    p_pr_rc.add_argument("--body", required=True)

    # employee
    p_emp = sub.add_parser("employee")
    s_emp = p_emp.add_subparsers(dest="subcommand", required=True)
    p_emp_ls = s_emp.add_parser("list")
    p_emp_ls.add_argument("--workbench", required=True)
    p_emp_ls.add_argument("--status", default=None)

    p_emp_dp = s_emp.add_parser("dispatch")
    p_emp_dp.add_argument("--workbench", required=True)
    p_emp_dp.add_argument("--title", required=True)
    p_emp_dp.add_argument("--brief", required=True)
    p_emp_dp.add_argument("--agent", default="antigravity", choices=("antigravity", "codex", "claude"))
    p_emp_dp.add_argument("--worktree", default=None)
    p_emp_dp.add_argument("--name", default=None)
    p_emp_dp.add_argument("--repo", default=None)
    p_emp_dp.add_argument("--branch", default=None)
    p_emp_dp.add_argument("--new-worktree", action="store_true")
    p_emp_dp.add_argument("--execute", action="store_true")

    p_emp_rp = s_emp.add_parser("report")
    p_emp_rp.add_argument("--workbench", required=True)
    p_emp_rp.add_argument("--id", required=True)
    p_emp_rp.add_argument("--status", required=True, choices=("done", "blocked", "needs_human", "working", "waiting_review"))
    p_emp_rp.add_argument("--summary", default="")

    p_emp_sc = s_emp.add_parser("screen")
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
        if args.group == "session":
            return _handle_session(args)
        if args.group == "config":
            return _handle_config(args)
        if args.group == "item":
            return _handle_item(args)
        if args.group == "inbox":
            res = archive_inbox_file(args.workbench, args.file, dest_subdir=args.dest)
            render_views(args.workbench)
            return _emit(ok=True, status="archived", data=res)
        if args.group == "tidy":
            res = tidy_workbench(args.workbench, mode=args.mode)
            return _emit(ok=True, status="tidied", data=res, warnings=res.get("warnings"))
        if args.group == "radar":
            return _handle_radar(args)
        if args.group == "pr":
            return _handle_pr(args)
        if args.group == "employee":
            return _handle_employee(args)
        return _emit(ok=False, status="bad_args", error=f"Unknown group: {args.group}", exit_code=EXIT_BAD_ARGS)
    except WorkbenchValidationError as exc:
        return _emit(ok=False, status="needs_human", data=exc.details, error=str(exc), exit_code=EXIT_NEEDS_HUMAN)
    except (ValueError, KeyError, FileNotFoundError, json.JSONDecodeError) as exc:
        return _emit(ok=False, status="bad_args", error=str(exc), exit_code=EXIT_BAD_ARGS)
    except Exception as exc:  # pragma: no cover
        return _emit(ok=False, status="error", error=str(exc), exit_code=EXIT_ERROR)


if __name__ == "__main__":
    raise SystemExit(main())
