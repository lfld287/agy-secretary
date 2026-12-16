#!/usr/bin/env python3
"""Minimal single-line JSON CLI for agy-secretary."""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import Any, NoReturn

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import desk_ops, employees, launcher, layout, letters, notes, watcher, workbench as wb  # noqa: E401

_CID_ENV = "ANTIGRAVITY_CONVERSATION_ID"
_ROOT_CID_ENV = "ANTIGRAVITY_ROOT_CONVERSATION_ID"
_NOTE_KINDS = tuple(layout.TOPIC_DIRS.keys())


class _UsageError(Exception):
    """CLI argument or usage error (exit code 2)."""


class _Parser(argparse.ArgumentParser):
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        kwargs.setdefault("allow_abbrev", False)
        super().__init__(*args, **kwargs)

    @staticmethod
    def _redact_extra_token(token: str) -> str:
        if token.startswith("-"):
            if "=" in token:
                return f"{token.split('=', 1)[0]}=[redacted]"
            return token
        return "[redacted]"

    def parse_args(
        self,
        args: Any = None,
        namespace: argparse.Namespace | None = None,
    ) -> argparse.Namespace:
        parsed, extras = self.parse_known_args(args, namespace)
        if extras:
            redacted = [self._redact_extra_token(token) for token in extras]
            self.error(f"unrecognized arguments: {' '.join(redacted)}")
        return parsed

    def error(self, message: str) -> NoReturn:
        redacted = re.sub(
            r"ignored explicit argument .*",
            "ignored explicit argument '[redacted]'",
            message,
            flags=re.DOTALL,
        )
        redacted = re.sub(
            r"(?<![A-Za-z0-9_-])(--?[A-Za-z0-9][A-Za-z0-9_-]*)=.*?(?=\s+--?[A-Za-z0-9]|\s+\[redacted\]|$)",
            r"\1=[redacted]",
            redacted,
            flags=re.DOTALL,
        )
        raise _UsageError(redacted)

    def exit(self, status: int = 0, message: str | None = None) -> NoReturn:
        if status != 0:
            raise _UsageError((message or "Invalid arguments").strip())
        if message:
            sys.stdout.write(message)
            sys.stdout.flush()
        raise SystemExit(0)


def _normalize_agy_args(argv: list[str]) -> list[str]:
    out: list[str] = []
    i = 0
    while i < len(argv):
        if argv[i] == "--agy-arg" and i + 1 < len(argv):
            out.append(f"--agy-arg={argv[i + 1]}")
            i += 2
        else:
            out.append(argv[i])
            i += 1
    return out


def _flatten(groups: list[list[str]] | None) -> list[str]:
    return [item for group in (groups or []) for item in group]


def _read_text(text: str | None, text_file: str | None) -> str:
    if text is not None:
        return text
    if text_file == "-":
        return sys.stdin.read()
    assert text_file is not None
    with open(text_file, "r", encoding="utf-8") as fh:
        return fh.read()


def _read_stdin_object() -> dict[str, Any]:
    raw = sys.stdin.read()
    if not raw.strip():
        raise _UsageError("Expected a JSON object on stdin")

    def _no_dup(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError("Duplicate JSON key")
        return obj

    try:
        data = json.loads(raw, object_pairs_hook=_no_dup)
    except ValueError as exc:
        raise _UsageError(f"Invalid JSON on stdin: {exc}") from exc
    if not isinstance(data, dict):
        raise _UsageError("Expected a JSON object on stdin")
    return data


def _resolve_root(wb_arg: str | None, *, allow_employee: bool) -> str:
    caller = letters.detect_caller_env()
    if caller["role"] == "employee":
        if not allow_employee:
            raise PermissionError("Employees may only invoke mail commands")
        emp_root = caller["root"]
        if wb_arg is not None and os.path.realpath(os.path.abspath(wb_arg)) != os.path.realpath(emp_root):
            raise PermissionError("Employee --workbench does not match AGY_SECRETARY_ROOT")
        return emp_root
    return os.path.abspath(wb_arg) if wb_arg is not None else os.getcwd()


def _cmd_init(a: argparse.Namespace) -> dict[str, Any]:
    root = _resolve_root(getattr(a, "workbench", None), allow_employee=False)
    cid = os.environ.get(_CID_ENV, "")
    root_cid = os.environ.get(_ROOT_CID_ENV, "")
    activate_cid: str | None = None
    if (
        isinstance(cid, str)
        and isinstance(root_cid, str)
        and bool(cid.strip())
        and cid == cid.strip()
        and "\0" not in cid
        and cid == root_cid
        and not wb.check_env_is_employee()
        and not any(name.startswith("AGY_SECRETARY_") for name in os.environ)
    ):
        try:
            same_dir = os.path.samefile(os.getcwd(), root)
        except OSError:
            same_dir = False
        if same_dir:
            activate_cid = cid
    return wb.init(root, roots=_flatten(a.root), activate_conversation_id=activate_cid)


def _cmd_probe(a: argparse.Namespace) -> dict[str, Any]:
    return {"status": wb.probe(_resolve_root(getattr(a, "workbench", None), allow_employee=False))}


def _cmd_view(a: argparse.Namespace) -> dict[str, Any]:
    return desk_ops.view(_resolve_root(getattr(a, "workbench", None), allow_employee=False))


def _cmd_render(a: argparse.Namespace) -> dict[str, Any]:
    return wb.render(_resolve_root(getattr(a, "workbench", None), allow_employee=False))


def _cmd_record_project(a: argparse.Namespace) -> dict[str, Any]:
    root = _resolve_root(getattr(a, "workbench", None), allow_employee=False)
    remotes = _flatten(a.remote)
    if a.stdin:
        if a.id is not None or a.path is not None or remotes:
            raise _UsageError("--stdin cannot be combined with --id, --path, or --remote")
        body = _read_stdin_object()
        if "kind" in body or "root" in body:
            raise ValueError("Unexpected reserved field in record payload")
    else:
        if a.id is None or a.path is None:
            raise _UsageError("Expected --stdin or both --id and --path")
        body = {"id": a.id, "path": a.path, **({"remotes": remotes} if remotes else {})}
    return desk_ops.record(root, kind="project", **body)


def _cmd_record_pr(a: argparse.Namespace) -> dict[str, Any]:
    root = _resolve_root(getattr(a, "workbench", None), allow_employee=False)
    extras = any(x is not None for x in (a.title, a.source_repo, a.ref, a.sha, a.conflict))
    if a.stdin:
        if any(x is not None for x in (a.key, a.error, a.state)) or extras:
            raise _UsageError("--stdin cannot be combined with PR field flags")
        body = _read_stdin_object()
        if "kind" in body or "root" in body:
            raise ValueError("Unexpected reserved field in record payload")
    else:
        if a.key is None or (a.error is None) == (a.state is None):
            raise _UsageError("Expected --stdin or --key with exactly one of --error or --state")
        if a.error is not None:
            if extras:
                raise _UsageError("--error cannot be combined with PR state/detail flags")
            body = {"key": a.key, "error": a.error}
        else:
            body = {"key": a.key, "state": a.state}
            for attr, key in (("title", "title"), ("source_repo", "sourceRepo"), ("ref", "ref"), ("sha", "sha"), ("conflict", "conflict")):
                if getattr(a, attr) is not None:
                    body[key] = getattr(a, attr)
    return desk_ops.record(root, kind="pr", **body)


def _cmd_notes_list(a: argparse.Namespace) -> dict[str, Any]:
    root = _resolve_root(getattr(a, "workbench", None), allow_employee=False)
    kinds = (a.kind,) if a.kind is not None else _NOTE_KINDS
    return {"topics": [{"kind": k, **item} for k in kinds for item in notes.read(root, k)]}


def _cmd_notes_read(a: argparse.Namespace) -> dict[str, Any]:
    root = _resolve_root(getattr(a, "workbench", None), allow_employee=False)
    item = notes.read(root, a.kind, a.topic)
    if item is None:
        return {"kind": a.kind, "topic": a.topic, "found": False, "revision": "0", "text": None}
    return {"kind": a.kind, "topic": a.topic, "found": True, **item}


def _cmd_notes_write(a: argparse.Namespace) -> dict[str, Any]:
    root = _resolve_root(getattr(a, "workbench", None), allow_employee=False)
    return {"kind": a.kind, **notes.write(root, a.kind, a.topic, _read_text(a.text, a.text_file), a.expected_revision)}


def _cmd_employee_register(a: argparse.Namespace) -> dict[str, Any]:
    root = _resolve_root(getattr(a, "workbench", None), allow_employee=False)
    return employees.register(
        root, a.path, source_repo=a.source_repo, ref=a.ref, sha=a.sha, replace=a.replace,
        agy_args=a.agy_arg or None, auto=a.auto,
    )


def _cmd_employee_launch(a: argparse.Namespace) -> dict[str, Any]:
    if a.repo is not None and a.sha is None:
        raise _UsageError("--repo requires --sha")
    if a.repo is not None and a.replace is not None:
        raise _UsageError("--repo cannot be combined with --replace")
    if a.text_file == "-" and a.grant_file == "-":
        raise _UsageError("Cannot read both --text-file and --grant-file from stdin")
    root = _resolve_root(getattr(a, "workbench", None), allow_employee=False)
    text = _read_text(a.text, a.text_file)
    grant = _read_text(a.grant, a.grant_file) if (a.grant is not None or a.grant_file is not None) else None
    return launcher.launch(
        root,
        a.path,
        text=text,
        repo=a.repo,
        sha=a.sha,
        source_repo=a.source_repo,
        ref=a.ref,
        replace=a.replace,
        agy_args=a.agy_arg or None,
        auto=a.auto,
        rex_session=a.rex_session,
        grant=grant,
        idempotency_key=a.idempotency_key,
    )


def _cmd_employee_retire(a: argparse.Namespace) -> dict[str, Any]:
    return employees.retire(_resolve_root(getattr(a, "workbench", None), allow_employee=False), a.id)


def _cmd_mail_send(a: argparse.Namespace) -> dict[str, Any]:
    root = _resolve_root(getattr(a, "workbench", None), allow_employee=True)
    if a.text_file == "-" and a.grant_file == "-":
        raise _UsageError("Cannot read both --text-file and --grant-file from stdin")
    text = _read_text(a.text, a.text_file)
    grant = _read_text(a.grant, a.grant_file) if (a.grant is not None or a.grant_file is not None) else None
    return letters.send(
        root, to=a.to, text=text, grant=grant, idempotency_key=a.idempotency_key, conversation_id=os.environ.get(_CID_ENV),
    )


def _cmd_mail_claim(a: argparse.Namespace) -> dict[str, Any]:
    root = _resolve_root(getattr(a, "workbench", None), allow_employee=True)
    return letters.claim(root, conversation_id=os.environ.get(_CID_ENV))


def _cmd_mail_inbox(a: argparse.Namespace) -> dict[str, Any]:
    root = _resolve_root(getattr(a, "workbench", None), allow_employee=True)
    return letters.inbox(
        root, with_actor=a.with_actor, unclaimed_only=a.unclaimed_only, limit=a.limit,
        conversation_id=os.environ.get(_CID_ENV),
    )


def _cmd_mail_watch(a: argparse.Namespace) -> dict[str, Any]:
    root = _resolve_root(getattr(a, "workbench", None), allow_employee=True)
    return watcher.watch(root, timeout=a.timeout, poll_interval=a.poll_interval, conversation_id=os.environ.get(_CID_ENV))


def _build_parser() -> _Parser:
    wb_opt = _Parser(add_help=False)
    wb_opt.add_argument("--workbench", metavar="DIR", default=argparse.SUPPRESS)
    parser = _Parser(prog="secretaryctl.py", parents=[wb_opt])
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_init = sub.add_parser("init", parents=[wb_opt])
    p_init.add_argument("--root", action="append", nargs="+", metavar="DIR", default=[])
    p_init.set_defaults(handler=_cmd_init)
    sub.add_parser("probe", parents=[wb_opt]).set_defaults(handler=_cmd_probe)
    sub.add_parser("view", parents=[wb_opt]).set_defaults(handler=_cmd_view)
    sub.add_parser("render", parents=[wb_opt]).set_defaults(handler=_cmd_render)

    rec = sub.add_parser("record", parents=[wb_opt]).add_subparsers(dest="record_cmd", required=True)
    p_proj = rec.add_parser("project", parents=[wb_opt])
    p_proj.add_argument("--stdin", action="store_true")
    p_proj.add_argument("--id")
    p_proj.add_argument("--path")
    p_proj.add_argument("--remote", action="append", nargs="+", metavar="NAME", default=[])
    p_proj.set_defaults(handler=_cmd_record_project)

    p_pr = rec.add_parser("pr", parents=[wb_opt])
    p_pr.add_argument("--stdin", action="store_true")
    for flag in ("--key", "--error", "--state", "--title", "--source-repo", "--ref", "--sha"):
        p_pr.add_argument(flag)
    conf = p_pr.add_mutually_exclusive_group()
    conf.add_argument("--conflict", dest="conflict", action="store_true", default=None)
    conf.add_argument("--no-conflict", dest="conflict", action="store_false")
    p_pr.set_defaults(handler=_cmd_record_pr)

    nt = sub.add_parser("notes", parents=[wb_opt]).add_subparsers(dest="notes_cmd", required=True)
    p_nlist = nt.add_parser("list", parents=[wb_opt])
    p_nlist.add_argument("--kind", choices=_NOTE_KINDS)
    p_nlist.set_defaults(handler=_cmd_notes_list)
    p_nread = nt.add_parser("read", parents=[wb_opt])
    p_nread.add_argument("--kind", required=True, choices=_NOTE_KINDS)
    p_nread.add_argument("--topic", required=True)
    p_nread.set_defaults(handler=_cmd_notes_read)
    p_nwrite = nt.add_parser("write", parents=[wb_opt])
    p_nwrite.add_argument("--kind", required=True, choices=_NOTE_KINDS)
    p_nwrite.add_argument("--topic", required=True)
    p_nwrite.add_argument("--expected-revision", required=True)
    ntext = p_nwrite.add_mutually_exclusive_group(required=True)
    ntext.add_argument("--text")
    ntext.add_argument("--text-file")
    p_nwrite.set_defaults(handler=_cmd_notes_write)

    emp = sub.add_parser("employee", parents=[wb_opt]).add_subparsers(dest="emp_cmd", required=True)
    p_ereg = emp.add_parser("register", parents=[wb_opt])
    p_ereg.add_argument("--path", required=True)
    for flag in ("--source-repo", "--ref", "--sha", "--replace"):
        p_ereg.add_argument(flag)
    p_ereg.add_argument("--auto", action="store_true")
    p_ereg.add_argument("--agy-arg", action="append", default=[])
    p_ereg.set_defaults(handler=_cmd_employee_register)
    p_elaunch = emp.add_parser("launch", parents=[wb_opt])
    p_elaunch.add_argument("--path", required=True)
    for flag in ("--repo", "--sha", "--source-repo", "--ref", "--replace", "--rex-session", "--idempotency-key"):
        p_elaunch.add_argument(flag)
    p_elaunch.add_argument("--auto", action="store_true")
    p_elaunch.add_argument("--agy-arg", action="append", default=[])
    ltext = p_elaunch.add_mutually_exclusive_group(required=True)
    ltext.add_argument("--text")
    ltext.add_argument("--text-file")
    lgrant = p_elaunch.add_mutually_exclusive_group()
    lgrant.add_argument("--grant")
    lgrant.add_argument("--grant-file")
    p_elaunch.set_defaults(handler=_cmd_employee_launch)
    p_eret = emp.add_parser("retire", parents=[wb_opt])
    p_eret.add_argument("--id", required=True)
    p_eret.set_defaults(handler=_cmd_employee_retire)

    mail = sub.add_parser("mail", parents=[wb_opt]).add_subparsers(dest="mail_cmd", required=True)
    p_msend = mail.add_parser("send", parents=[wb_opt])
    p_msend.add_argument("--to")
    mtext = p_msend.add_mutually_exclusive_group(required=True)
    mtext.add_argument("--text")
    mtext.add_argument("--text-file")
    mgrant = p_msend.add_mutually_exclusive_group()
    mgrant.add_argument("--grant")
    mgrant.add_argument("--grant-file")
    p_msend.add_argument("--idempotency-key")
    p_msend.set_defaults(handler=_cmd_mail_send)
    mail.add_parser("claim", parents=[wb_opt]).set_defaults(handler=_cmd_mail_claim)
    p_minbox = mail.add_parser("inbox", parents=[wb_opt])
    p_minbox.add_argument("--with", dest="with_actor")
    p_minbox.add_argument("--unclaimed-only", action="store_true")
    p_minbox.add_argument("--limit", type=int, default=50)
    p_minbox.set_defaults(handler=_cmd_mail_inbox)
    p_mwatch = mail.add_parser("watch", parents=[wb_opt])
    p_mwatch.add_argument("--timeout", type=float, default=1800.0)
    p_mwatch.add_argument("--poll-interval", type=float, default=1.0)
    p_mwatch.set_defaults(handler=_cmd_mail_watch)
    return parser


def _emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, allow_nan=False) + "\n")
    sys.stdout.flush()


def _sanitize(msg: str) -> str:
    gen = os.environ.get(layout.ENV_GENERATION)
    return msg.replace(gen, "[redacted]") if gen else msg


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    try:
        args = _build_parser().parse_args(_normalize_agy_args(raw_argv))
        data = args.handler(args)
    except _UsageError as exc:
        _emit({"ok": False, "error": _sanitize(str(exc))})
        return 2
    except (ValueError, PermissionError, OSError) as exc:
        _emit({"ok": False, "error": _sanitize(str(exc))})
        return 1
    _emit({"ok": True, "data": data})
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
