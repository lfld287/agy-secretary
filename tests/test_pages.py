"""Generated Markdown is a deterministic, safe projection, not another ledger."""
from copy import deepcopy
from pathlib import Path
import re
import sys
import unittest
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import layout
import pages


KEY = 'github.com/base/app#42'
ROOTS = {'DASHBOARD.md', 'TASKS.md', 'EMPLOYEES.md', 'prs/README.md'}


def topic(kind, key, text, mtime=0):
    folder = layout.TOPIC_DIRS[kind]
    return dict(kind=kind, key=key, text=text, path=f'{folder}/{key}.md', mtime_ns=mtime)


def make_pr(**fields):
    pr = dict(key=KEY, state='UNKNOWN', title=None, error=None, fetchedAt=None,
              sourceRepo=None, ref=None, sha=None, conflict=None,
              checks={}, failures=[], reviewCount=0, activeReviewCount=0, activeReviews=[])
    pr.update(fields)
    return pr


def summary(**fields):
    data = dict(roots=[], warnings=[], projects={}, trees={}, prs={}, unclaimed={}, mailActivity={})
    data.update(fields)
    return data


class PagesTest(unittest.TestCase):
    def test_layout_constants_and_marker_alignment(self):
        self.assertEqual(layout.SCHEMA_VERSION, 3)
        self.assertEqual(layout.ENV_ROOT, 'AGY_SECRETARY_ROOT')
        self.assertEqual(layout.ENV_ID, 'AGY_SECRETARY_ID')
        self.assertEqual(layout.ENV_GENERATION, 'AGY_SECRETARY_GENERATION')
        self.assertEqual(layout.TOPIC_DIRS, {'project': 'notes', 'user': 'recipes', 'followup': 'tasks'})
        self.assertEqual(layout.FIXED_DIRS, ('notes', 'recipes', 'tasks', 'prs', 'archive', 'worktrees'))
        self.assertEqual(layout.PR_INDEX, 'prs/README.md')
        self.assertEqual(layout.GENERATED_MARKER, '<!-- agy-secretary:generated -->')
        self.assertEqual(pages.MARKER, layout.GENERATED_MARKER)

    def test_empty_pages_show_navigation_and_explain_generated_status(self):
        result = pages.render(summary(), [])
        self.assertEqual(result.keys(), ROOTS)
        for path, page in result.items():
            with self.subTest(path=path):
                self.assertEqual(page.splitlines()[0], '<!-- agy-secretary:generated -->')
                self.assertIn('自动生成', page)
                self.assertIn('暂无', page)
                self.assertTrue(page.endswith('\n'))
                self.assertIn('(../DASHBOARD.md)' if path.startswith('prs/') else '(DASHBOARD.md)', page)
        for path in ROOTS - {'DASHBOARD.md'}:
            self.assertIn(f'({path})', result['DASHBOARD.md'])

    def test_recent_excerpts_and_all_source_links_are_stable_and_encoded(self):
        notes = [topic('project', f'项目 #({i})', '旧内容', i) for i in range(8)]
        notes += [topic('user', '偏好+%[你好]', '写周报\n先总结' + '。' * 200 + '仅全文', 21),
                  topic('followup', '核对&确认', '联系小王', 20)]
        data = summary()
        before = deepcopy(notes)
        result = pages.render(data, notes)
        self.assertEqual(notes, before)
        self.assertEqual(result, pages.render(dict(data, asOf=100), notes[::-1]))
        desk = result['DASHBOARD.md']
        for note in notes:
            self.assertIn(f"({quote(note['path'])})", desk)
        self.assertLess(desk.index('写周报'), desk.index('联系小王'))
        self.assertLess(desk.index('联系小王'), desk.index('旧内容'))
        self.assertIn('先总结', desk)
        self.assertNotIn('仅全文', desk)
        self.assertNotIn('写周报', result['TASKS.md'])

    def test_tasks_show_full_literal_text_without_interpreting_status_or_markup(self):
        body = '首行\n~~~\n```\n# 任意标题\n<script>alert(1)</script>\n\n![img](https://bad)\n尾行'
        notes = [topic('followup', '核对 1', body), topic('followup', '核对 2', '另一个事项')]
        tasks = pages.render(summary(), notes)['TASKS.md']
        for note in notes:
            self.assertIn(f"({quote(note['path'])})", tasks)
            self.assertIn(note['text'], tasks)
        self.assertNotIn('已完成', tasks)
        self.assertRegex(tasks, r'(?m)^(`{4,}|~{4,})\n' + re.escape(body) + r'\n\1$')

    def test_employee_activity_does_not_publish_credentials_or_absolute_tree_paths(self):
        pid, tid = 'a' * 64, 'b' * 64
        rel_path = f'worktrees/{pid}/{tid}'
        tree = dict(id=tid, projectId=pid, path='/secret-root/' + rel_path, ref='refs/heads/fix/mail',
                    sourceRepo='github.com/fork/app', status='registered',
                    grant='secret-grant', generation='secret-generation',
                    sessionId='secret-session', windowId='secret-window', blockId='secret-block')
        project = dict(id=pid, path='/code/mail-app', remotes=[tree['sourceRepo']])
        mail_activity = {tid: {'received': {'createdAt': 1}, 'sent': {'createdAt': 1, 'claimedAt': 3}}}
        data = summary(trees={tid: tree}, projects={pid: project},
                       unclaimed={tid: 1, 'secretary': 0}, mailActivity=mail_activity)
        result = pages.render(data, [])
        self.assertNotIn('secret-', ''.join(result.values()))
        desk, employees = result['DASHBOARD.md'], result['EMPLOYEES.md']
        for detail in ('mail-app', 'fix/mail', 'registered', rel_path, '未读：1 封', '收信', '发信', '已领取', '未领取'):
            self.assertIn(detail, employees)
        self.assertNotIn('已完成', employees)
        self.assertIn('fix/mail', desk)
        self.assertIn('员工未读 1 封', desk)

    def test_only_registered_addresses_are_current_and_history_is_not_a_warning(self):
        tid = 'f' * 64
        trees = {tid: dict(status='registered', registeredAt=1, path='/private/worktrees/团队/新地址'),
                 'old': dict(status='retired', retiredAt=2, grant='secret-grant', generation='secret-generation'),
                 'legacy': dict(status='historical', error='old failure')}
        mail_activity = {'old': {'received': {'createdAt': 1, 'returnedAt': 2}}}
        result = pages.render(summary(trees=trees, mailActivity=mail_activity), [])
        desk, staff = result['DASHBOARD.md'], result['EMPLOYEES.md']
        for word in ('1 个登记', tid, '暂无已记录的警告'):
            self.assertIn(word, desk)
        for word in ('retired', 'historical', 'old failure', 'legacy', 'old', '尚未就绪'):
            self.assertNotIn(word, desk)
        for word in (tid, 'worktrees/团队/新地址', '登记时间', '撤销时间', '已退回', 'old failure',
                     'retired', 'historical'):
            self.assertIn(word, staff)
        for word in ('secret-grant', 'secret-generation', '/private'):
            self.assertNotIn(word, staff)

    def test_employee_watcher_active_optional_projection(self):
        trees = {
            'emp-live': dict(status='registered', watcherActive=True),
            'emp-idle': dict(status='registered', watcherActive=False),
            'emp-none': dict(status='registered', watcherActive=None),
            'emp-plain': dict(status='registered'),
            'emp-int': dict(status='registered', watcherActive=1),
        }
        staff = pages.render(summary(trees=trees), [])['EMPLOYEES.md']
        sections = {sec.splitlines()[0]: sec for sec in staff.split('\n## ')[1:]}
        self.assertIn('- 监听进程：运行中', sections['emp-live · registered'])
        self.assertIn('- 监听进程：未运行', sections['emp-idle · registered'])
        for header in ('emp-none · registered', 'emp-plain · registered', 'emp-int · registered'):
            self.assertNotIn('监听进程', sections[header])

    def test_pr_list_grouped_by_repo_with_safe_deterministic_detail_paths_and_links(self):
        keys = [KEY, 'github.com/base/app#9', 'github.com/a-b/c#1', 'github.com/a/b-c#1',
                'github.com/a/' + 'x' * 270 + '#1', '../../untrusted#3']
        prs = {key: make_pr(key=key, state='UNKNOWN', error='offline') for key in keys}
        data = summary(prs=prs)
        result = pages.render(data, [])
        self.assertEqual(result, pages.render(summary(prs=dict(reversed(prs.items()))), []))
        index = result['prs/README.md']
        self.assertEqual(index.count('## github.com/base/app\n'), 1)
        self.assertIn('offline', result['DASHBOARD.md'])
        details = result.keys() - ROOTS
        self.assertEqual(len(details), len(keys))
        self.assertTrue(any('base-app-42' in path for path in details))
        for path in details:
            self.assertRegex(path, r'^prs/[a-z0-9-]{1,200}\.md$')
            self.assertIn(f'({path[4:]})', index)
            self.assertIn('(README.md)', result[path])
            self.assertIn('(../DASHBOARD.md)', result[path])
            self.assertIn('offline', result[path])
            self.assertIn('暂无', result[path])

    def test_pr_details_and_dashboard_distinguish_stale_conflict_failure_and_review_facts(self):
        review = dict(author='Ada', kind='inline', path='app.py', line=7, state='CHANGES_REQUESTED')
        pr = make_pr(key=KEY, state='OPEN', title='修复登录', error='超出额度',
                     sourceRepo='github.com/fork/app', ref='refs/heads/login', sha='c' * 40,
                     conflict=True, checks={'failure': 1, 'pending': 1}, failures=['lint'],
                     fetchedAt=10, reviewCount=2, activeReviewCount=1, activeReviews=[review])
        result = pages.render(summary(prs={KEY: pr}), [])
        page = result[(result.keys() - ROOTS).pop()]
        for word in ('修复登录', '冲突', '失败', '超出额度'):
            self.assertIn(word, result['DASHBOARD.md'])
            self.assertIn(word, page)
        for word in ('lint', '等待', 'Ada', 'app.py:7', 'CHANGES', '1970-01-01', '上次成功记录'):
            self.assertIn(word, page)
        for word in ('本地项目', '跟踪', '刷新'):
            self.assertNotIn(word, ''.join(result.values()))

    def test_untrusted_fields_cannot_create_markup_or_break_out_of_links(self):
        payload = 'x](javascript:bad) ![p](http://evil) <img> `cmd`\n# 新标题'
        pr = make_pr(key=KEY, title=payload, state='UNKNOWN', checks={payload: 1})
        data = summary(prs={KEY: pr},
                       trees={payload: dict(status='registered', path='/root/worktrees/' + payload, ref=payload)})
        note = topic('user', 'x](javascript:bad)', payload)
        result = pages.render(data, [note])
        for page in result.values():
            for markup in ('](javascript:', '![p]', '<img>', '`cmd`', '\n# 新标题', '(worktrees/..'):
                self.assertNotIn(markup, page)
        for bad in ('../escape.md', 'recipes/../escape.md', 'javascript:bad'):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                pages.render(data, [dict(note, path=bad)])


if __name__ == '__main__':
    unittest.main()
