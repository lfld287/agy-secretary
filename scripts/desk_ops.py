"""Optional local snapshots and a read-only brief. No external discovery or routing."""
from __future__ import annotations

from collections import Counter
import re
import time

import notes
import workbench as wb


def _text(value, limit=512):
    """Bound untrusted display text. Never use this to transform an authorization target."""
    if not isinstance(value, str):
        return None
    text = value[:limit]
    text = re.sub(r'(?i)\b(?:https?|ssh)://\S+', '[link]', text)
    text = re.sub(r'(?i)\b(?:bearer\s+|(?:token|password|secret)\s*[:=]\s*)\S+|'
                  r'\b(?:gh[pousr]_|github_pat_)\w+', '[redacted]', text)
    return ''.join(c if c.isprintable() else ' ' for c in text) + ('…' if len(value) > limit else '')


def _fields(item, names):
    return {k: item[k] for k in names.split() if k in item and not isinstance(item[k], (dict, list))}


def _project(project):
    return dict(_fields(project, 'id path sessionId available unknownRemote'), remotes=project.get('remotes', []))


def _tree(tree, *, root=None, tid=None):
    out = _fields(tree, 'id projectId sourceRepo ref sha path sessionId windowId blockId readyAt registeredAt retiredAt')
    registered = wb.is_tree_registered(tree)
    if registered:
        out['status'] = 'registered'
    else:
        out['status'] = 'retired' if tree.get('status') == 'retired' else 'historical'
    error = tree.get('error')
    if isinstance(error, str) and error:
        for secret_field in ('generation', 'grant'):
            secret = tree.get(secret_field)
            if isinstance(secret, str) and secret:
                error = error.replace(secret, '[redacted]')
        out['error'] = _text(error)
    if root is not None and registered:
        actor = tid if tid is not None else tree.get('id')
        generation = tree.get('generation')
        if isinstance(actor, str) and isinstance(generation, str):
            try:
                out['watcherActive'] = wb.is_watcher_active(root, actor, generation)
            except ValueError:
                pass
    return out


def _review(item):
    return dict(_fields(item, 'id version kind state line'), author=_text(item.get('author'), 100),
                path=_text(item.get('path')))


def _pr_state(value):
    normalized = value.strip().upper() if isinstance(value, str) else None
    return normalized if normalized in ('OPEN', 'CLOSED', 'MERGED', 'UNKNOWN') else value


def _pr(pr):
    checks = pr.get('checks', [])
    reviews = pr.get('reviews', [])
    active = [r for r in reviews if r.get('isResolved', False) is False
              and r.get('isOutdated', False) is False]
    out = _fields(pr, 'key state sourceRepo ref sha conflict')
    if 'state' in out:
        out['state'] = _pr_state(out['state'])
    out.update(title=_text(pr.get('title')), error=_text(pr.get('error')), fetchedAt=pr.get('fetchedAt'),
               checks=dict(Counter(c['status'] for c in checks)),
               failures=[_text(c.get('name'), 120) for c in checks if c['status'] == 'failure'][:10],
               reviewCount=len(reviews), activeReviewCount=len(active),
               activeReviews=[_review(item) for item in active[:10]])
    return out


def _mail(state):
    counts = Counter()
    activity = {}
    for message in state['messages'].values():
        to, sender = message.get('to'), message.get('sender')
        tid = sender if to == 'secretary' else (to if sender == 'secretary' else None)
        tree = state['trees'].get(tid) if isinstance(tid, str) else None
        gen = tree.get('generation') if isinstance(tree, dict) else None
        if not (tree and isinstance(gen, str) and gen and gen == message.get('generation')):
            continue
        if wb.is_message_deliverable(message) and (to == 'secretary' or wb.is_tree_registered(tree)):
            counts[to] += 1
        # Include historical activity without exposing the letter, id or generation.
        times = {k: message[k] for k in ('createdAt', 'claimedAt', 'returnedAt')
                 if type(message.get(k)) in (int, float)}
        if 'createdAt' in times:
            direction = 'sent' if to == 'secretary' else 'received'
            latest = activity.setdefault(tid, {})
            if direction not in latest or times['createdAt'] >= latest[direction]['createdAt']:
                latest[direction] = times
    return dict(counts), activity


def summary(cfg: dict, state: dict, *, root: str | None = None) -> dict:
    """Project one saved snapshot; probes watcher liveness only when root is given."""
    counts, activity = _mail(state)
    return dict(roots=cfg['roots'], warnings=[],
                projects={k: _project(v) for k, v in state['projects'].items()},
                trees={k: _tree(v, root=root, tid=k) for k, v in state['trees'].items()},
                prs={k: _pr(v) for k, v in state['prs'].items()},
                unclaimed=counts, mailActivity=activity)


def view(root: str) -> dict:
    """Read saved facts without checking external resources or claiming mail."""
    with wb.documents(root) as (desk, cfg, state):
        stale = wb.views_stale(desk)
    result = summary(cfg, state, root=root)
    if stale:
        result['warnings'].append('Generated pages may be stale; run render, not the original operation.')
    result['asOf'] = time.time()
    return result


def _nonempty(value):
    return isinstance(value, str) and bool(value.strip()) and '\0' not in value


def _validate_pr(body):
    if not _nonempty(body.get('key')):
        raise ValueError('Expected a PR key')
    if 'error' in body:
        if set(body) != {'key', 'error'} or not _nonempty(body['error']):
            raise ValueError('Expected only key and error for a failed PR observation')
        return
    text = {'title', 'sourceRepo', 'ref', 'sha'}
    if (not _nonempty(body.get('state')) or set(body) - text - {'key', 'state', 'checks', 'reviews', 'conflict'}
            or any(not isinstance(body[k], str) for k in text & body.keys())
            or body.get('conflict') is not None and not isinstance(body['conflict'], bool)):
        raise ValueError('Invalid PR snapshot')
    checks = body.get('checks', [])
    if not isinstance(checks, list) or not all(
            isinstance(c, dict) and set(c) == {'name', 'status'} and all(map(_nonempty, c.values()))
            for c in checks):
        raise ValueError('Expected checks with name and status')
    reviews = body.get('reviews', [])
    if not isinstance(reviews, list):
        raise ValueError('Expected an array of review summaries')
    fields = {'id', 'version', 'kind', 'state', 'author', 'path'}
    flags = {'isResolved', 'isOutdated'}
    for r in reviews:
        if (not isinstance(r, dict) or not r or set(r) - fields - flags - {'line'}
                or any(not isinstance(r[k], str) and r[k] is not None for k in fields & r.keys())
                or any(not isinstance(r[k], bool) for k in flags & r.keys())
                or r.get('line') is not None and type(r['line']) is not int):
            raise ValueError('Invalid review summary')


def record(root: str, *, kind=None, **body) -> dict:
    """Save one secretary observation; paths and repository labels are data only."""
    notes.require_secretary(root)
    if kind == 'project':
        remotes = body.get('remotes', [])
        if (set(body) - {'id', 'path', 'remotes'} or not _nonempty(body.get('id'))
                or not _nonempty(body.get('path')) or not isinstance(remotes, list)
                or not all(map(_nonempty, remotes))):
            raise ValueError('Expected project id, path and optional remote names')
    elif kind == 'pr':
        _validate_pr(body)
    else:
        raise ValueError('Expected record kind project or pr')

    def save(state):
        wb.check_secretary_session(state)
        if kind == 'project':
            project = state['projects'].setdefault(body['id'], {'remotes': []})
            project.update(body)
            return dict(kind=kind, project=_project(project))
        key = body['key']
        if 'error' in body:
            pr = state['prs'].setdefault(key, dict(key=key, state='UNKNOWN'))
            pr['error'] = body['error']
        else:
            pr = state['prs'][key] = dict(body, state=_pr_state(body['state']), fetchedAt=time.time())
        return dict(kind=kind, pr=_pr(pr))

    return wb.mutate(root, save)
