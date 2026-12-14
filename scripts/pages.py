"""Pure Markdown projections of one desk summary and its visible topic files."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import html
import re
from urllib.parse import quote

from layout import GENERATED_MARKER, PR_INDEX, TOPIC_DIRS


MARKER = GENERATED_MARKER
_PR_PREFIX, _PR_LIST = PR_INDEX.rsplit('/', 1)
_PR_PREFIX += '/'


def _text(value):
    """One line of literal text, including inside a Markdown link label."""
    if value is None:
        return '未知'
    line = ''.join(c if c.isprintable() else ' ' for c in str(value))
    line = html.escape(' '.join(line.split()), quote=False)
    line = re.sub(r'([\\`*_\[\]()|~$]|^[#+=-]|:(?=//))', r'\\\1', line)
    return re.sub(r'^(\d+)\.', r'\1\\.', line)


def _when(value):
    if type(value) not in (int, float):
        return '未知'
    try:
        return datetime.fromtimestamp(value, timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
    except (ValueError, OverflowError, OSError):
        return '未知'


def _page(title, lines, *, in_prs=False):
    root, index = ('../', _PR_LIST) if in_prs else ('', PR_INDEX)
    nav = (f'[总览]({root}DASHBOARD.md) · [待办]({root}TASKS.md) · '
           f'[员工]({root}EMPLOYEES.md) · [PR 列表]({index})')
    return '\n'.join([MARKER, '', f'# {title}', '', '> 自动生成，请勿直接编辑。', '', nav, '', *lines]).rstrip() + '\n'


def _topic_link(topic):
    path = topic['path']
    parts = path.split('/')
    if (len(parts) != 2 or parts[0] != TOPIC_DIRS[topic['kind']] or not parts[1].endswith('.md')
            or parts[1].startswith('.') or '\\' in path):
        raise ValueError('Invalid topic path')
    return f"[{_text(topic['key'])}]({quote(path)})"


def _tasks(tasks):
    lines = ['点击主题可编辑源文件。待办、提醒及后续进展以原文为准。', '']
    for topic in tasks:
        # Use a longer fence than any in the original, so Markdown and HTML stay literal.
        text = topic['text']
        fence = '~' * max(3, 1 + max(map(len, re.findall(r'~+', text)), default=0))
        lines.extend([f'## {_topic_link(topic)}', '', fence, text, fence, ''])
    if not tasks:
        lines.append('暂无待办或提醒。')
    return _page('待办与提醒', lines)


def _branch(item):
    ref = item.get('ref')
    return _text(ref.removeprefix('refs/heads/') if ref else None)


def _employee(tid, tree):
    fields = [_text(tid), _text(tree['status'])]
    if tree.get('sourceRepo'):
        fields.append(_text(tree['sourceRepo']))
    if tree.get('ref'):
        fields.append(_branch(tree))
    return ' · '.join(fields)


def _letter(times):
    if not times:
        return '暂无'
    if 'returnedAt' in times:
        status = '已退回 ' + _when(times['returnedAt'])
    elif 'claimedAt' in times:
        status = '已领取 ' + _when(times['claimedAt'])
    else:
        status = '未领取'
    return f"{_when(times['createdAt'])}（{status}）"


def _employees(summary, trees):
    lines = ['registered 表示邮箱已登记，不代表在线或任务完成。retired（已撤销）和 historical（旧记录）仅供查阅。', '']
    for tid, tree in trees:
        lines.extend([f'## {_employee(tid, tree)}', ''])
        # The desk root is not part of a summary. Show a suffix, never infer a link.
        _, marker, suffix = (tree.get('path') or '').rpartition('/worktrees/')
        if marker and suffix:
            lines.append(f'- 目录末段：worktrees/{_text(suffix)}')
        project = summary['projects'].get(tree.get('projectId'))
        if project:
            lines.append(f"- 本地项目：{_text(project.get('path'))}")
        for field, label in (('registeredAt', '登记'), ('retiredAt', '撤销')):
            if field in tree:
                lines.append(f'- {label}时间：{_when(tree[field])}')
        if tree.get('error'):
            lines.append(f"- 记录中的错误：{_text(tree['error'])}")
        mail = summary.get('mailActivity', {}).get(tid, {})
        if tree['status'] == 'registered':
            lines.append(f"- 未读：{summary['unclaimed'].get(tid, 0)} 封")
        if isinstance(tree.get('watcherActive'), bool):
            lines.append(f"- 监听进程：{'运行中' if tree['watcherActive'] else '未运行'}")
        lines.extend([f"- 最近收信：{_letter(mail.get('received'))}",
                      f"- 最近发信：{_letter(mail.get('sent'))}", ''])
    if not trees:
        lines.append('暂无员工登记。')
    return _page('员工与工作树', lines)


def _pr_filename(key):
    repo, _, number = key.rpartition('#')
    slug = re.sub('[^a-z0-9]+', '-', repo.lower())[:80].strip('-') or 'pr'
    number = number if re.fullmatch('[0-9]{1,10}', number) else 'unknown'
    tag = hashlib.sha256(key.encode()).hexdigest()[:16]
    return f'{slug}-{number}-{tag}.md'


def _pr_issues(pr):
    issues = []
    if pr.get('error'):
        issues.append('最近记录的错误：' + _text(pr['error']))
    if pr.get('state') == 'OPEN':
        if pr.get('conflict') is True:
            issues.append('合并冲突')
        failures = pr['checks'].get('failure', 0)
        if failures:
            issues.append(f'{failures} 项检查失败')
    return issues


def _pr_link(key, pr, prefix=''):
    title = _text(pr.get('title') or '暂无标题')
    return f"[{_text(key)} · {title}]({prefix}{_pr_filename(key)}) · {_text(pr.get('state'))}"


def _detail(key, pr):
    lines = [f"- 本地记录状态：{_text(pr.get('state'))}"]
    if pr.get('error'):
        lines.append(f"- 最近记录的错误：{_text(pr['error'])}")
    last = _when(pr['fetchedAt']) if pr['fetchedAt'] is not None else '暂无成功记录'
    conflict = {True: '有', False: '无'}.get(pr.get('conflict'), '未知')
    lines.extend([f'- 上次成功记录：{last}', f"- 来源：{_text(pr.get('sourceRepo'))} · {_branch(pr)}",
                  f"- 提交：{_text(pr.get('sha'))}", f'- 合并冲突：{conflict}'])

    labels = {'failure': '失败', 'pending': '等待', 'success': '成功', 'unknown': '未知'}
    checks = [f"{labels.get(k, _text(k))} {n}" for k, n in sorted(pr['checks'].items())]
    lines.extend(['', '## 检查', '', ' · '.join(checks) or '暂无检查记录。'])
    if pr['failures']:
        lines.extend(['', '失败项（最多 10 项）：', ''])
        lines.extend(f'- {_text(name)}' for name in pr['failures'])
    lines.extend(['', '## 审查', '', f"共 {pr['reviewCount']} 条，活跃 {pr['activeReviewCount']} 条（最多列出 10 条）。", ''])
    for review in pr['activeReviews']:
        fields = [review.get('author') or '匿名', review.get('kind'), review.get('state')]
        if review.get('path'):
            location = review['path']
            if review.get('line') is not None:
                location += ':' + str(review['line'])
            fields.append(location)
        lines.append('- ' + ' · '.join(_text(s) for s in fields if s))
    if not pr['activeReviews']:
        lines.append('暂无活跃审查意见。')
    return _page(f"{_text(key)} · {_text(pr.get('title') or '暂无标题')}", lines, in_prs=True)


def _pr_pages(prs):
    result, lines = {}, []
    previous = None
    for key, pr in prs:
        repo = key.rpartition('#')[0]
        if repo != previous:
            if lines:
                lines.append('')
            lines.extend([f'## {_text(repo)}', ''])
            previous = repo
        lines.append('- ' + ' · '.join([_pr_link(key, pr), *_pr_issues(pr)]))
        path = _PR_PREFIX + _pr_filename(key)
        if path in result:
            raise ValueError('Conflicting PR detail paths')
        result[path] = _detail(key, pr)
    result[PR_INDEX] = _page('按仓库查看 PR（本地记录）', lines or ['暂无 PR 记录。'], in_prs=True)
    return result


def _dashboard(summary, topics, tasks, trees, prs):
    counts = summary['unclaimed']
    incoming = counts.get('secretary', 0)
    active = [(key, pr) for key, pr in prs if pr.get('state') == 'OPEN']
    registered = [(tid, tree) for tid, tree in trees if tree['status'] == 'registered']
    lines = ['## 当前关注', '', f'- [待办与提醒](TASKS.md)：{len(tasks)} 个主题',
             f'- [员工](EMPLOYEES.md)：{len(registered)} 个登记 · 秘书未读 {incoming} 封 · 员工未读 {sum(counts.values()) - incoming} 封',
             f'- [PR 列表]({PR_INDEX})：本地记录开放 {len(active)} / 共 {len(prs)}']
    lines.extend(f'- {_employee(tid, tree)}' for tid, tree in registered[:5])
    for key, pr in active[:5]:
        lines.append(f"- {_pr_link(key, pr, _PR_PREFIX)} · 活跃审查 {pr['activeReviewCount']} 条")

    warnings = [_text(w) for w in sorted(summary['warnings'])]
    for key, pr in prs:
        issues = _pr_issues(pr)
        if issues:
            warnings.append(' · '.join([_pr_link(key, pr, _PR_PREFIX), *issues]))
    lines.extend(['', '## 记录中的警告', ''])
    lines.extend(f'- {w}' for w in warnings or ['暂无已记录的警告。'])

    lines.extend(['', '## 最近记录', ''])
    for topic in sorted(topics, key=lambda t: (-t['mtime_ns'], t['path']))[:5]:
        excerpt = ' '.join(topic['text'].split())
        if len(excerpt) > 80:
            excerpt = excerpt[:80] + '…'
        lines.append(f'- {_topic_link(topic)}：{_text(excerpt)}')
    if not topics:
        lines.append('暂无记录。')
    for kind, name in (('project', '项目笔记'), ('user', '偏好与做法')):
        lines.extend(['', '## ' + name, ''])
        links = [_topic_link(t) for t in topics if t['kind'] == kind]
        lines.extend(f'- {link}' for link in links or ['暂无记录。'])
    return _page('工作台总览', lines)


def render(summary: dict, topics: list[dict]) -> dict[str, str]:
    """Return only generated, desk-relative paths. No clock, I/O or state changes."""
    topics = sorted(topics, key=lambda t: t['path'])
    tasks = [t for t in topics if t['kind'] == 'followup']
    trees = sorted(summary['trees'].items(), key=lambda item: (item[1]['status'] != 'registered', item[0]))
    prs = sorted(summary['prs'].items())
    return {**_pr_pages(prs), 'EMPLOYEES.md': _employees(summary, trees), 'TASKS.md': _tasks(tasks),
            'DASHBOARD.md': _dashboard(summary, topics, tasks, trees, prs)}
