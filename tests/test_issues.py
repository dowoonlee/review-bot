import unittest
from unittest.mock import patch
from lib import issues, github

ISSUE = {'repo': 'org/repo', 'number': 7, 'updatedAt': 'now', 'priority': 'Low', 'account': 'me'}
STATUS_FIELD = {'options': [{'name': 'Todo'}, {'name': 'In progress'}, {'name': 'Resolved'}]}

SEARCH_NODE = {
    'number': 7, 'title': 'Fix login', 'url': 'https://github.com/org/repo/issues/7',
    'createdAt': '2026-10-01T00:00:00Z', 'updatedAt': '2026-10-02T00:00:00Z',
    'repository': {'nameWithOwner': 'org/repo'}, 'author': {'login': 'them'},
    'labels': {'nodes': [{'name': 'project:CO'}, {'name': 'company:공통'}]},
    'milestone': {'title': 'Sprint 12', 'dueOn': '2026-10-30T00:00:00Z'},
    'comments': {'totalCount': 3}, 'issueType': {'name': 'Bug'},
    'issueFieldValues': {'nodes': [
        {'optionId': 'OPT_HIGH', 'field': {'name': 'Priority', 'options': [
            {'id': 'OPT_URGENT', 'name': 'Urgent'}, {'id': 'OPT_HIGH', 'name': 'High'}]}},
        {'value': '2026-10-20', 'field': {'name': 'Target date'}},
    ]},
    # 첫 프로젝트에는 Status 가 비어 있다 — 값이 있는 다음 프로젝트 것을 쓴다.
    'projectItems': {'nodes': [
        {'fieldValueByName': None},
        {'fieldValueByName': {'name': 'In progress', 'field': STATUS_FIELD}},
    ]},
}


def _page(nodes, more=False, cursor=None):
    return {'data': {'search': {'issueCount': len(nodes), 'nodes': nodes,
                                'pageInfo': {'hasNextPage': more, 'endCursor': cursor}}}}


class IssueTests(unittest.TestCase):
    def test_search_rows_resolve_priority_option_names_without_hardcoded_ids(self):
        page = {'data': {'search': {'issueCount': 1, 'pageInfo': {'hasNextPage': False},
                                    'nodes': [SEARCH_NODE]}}}
        with patch.object(github, '_gh_json', return_value=page):
            rows, warnings = github.assigned_issues(account='me')
        self.assertEqual(warnings, [])
        row = rows[0]
        self.assertEqual((row['repo'], row['number'], row['priority'], row['targetDate']), ('org/repo', 7, 'High', '2026-10-20'))
        self.assertEqual(row['labels'], ['project:CO', 'company:공통'])
        self.assertEqual((row['milestone'], row['type'], row['comments'], row['account']), ('Sprint 12', 'Bug', 3, 'me'))
        self.assertEqual((row['status'], row['statusOrder']), ('In progress', 1))

    def test_search_stops_at_cap_with_a_warning_instead_of_silently_truncating(self):
        def page(cursor):
            return {'data': {'search': {'issueCount': 500, 'pageInfo': {'hasNextPage': True, 'endCursor': cursor},
                                        'nodes': [dict(SEARCH_NODE, number=n) for n in range(1, 51)]}}}
        pages = iter([page('c1'), page('c2'), page('c3'), page('c4'), page('c5')])
        with patch.object(github, '_gh_json', side_effect=lambda *a, **k: next(pages)):
            rows, warnings = github.assigned_issues()
        self.assertEqual(len(rows), github.ASSIGNED_ISSUES_CAP)
        self.assertEqual(len(warnings), 1)

    def test_status_is_none_when_issue_is_on_no_board_or_status_is_empty(self):
        self.assertEqual(github.issue_status({}), (None, None))
        self.assertEqual(github.issue_status({'projectItems': {'nodes': [{'fieldValueByName': None}]}}), (None, None))
        # 옵션 표가 없어도 이름은 살린다 — 순서만 모른다.
        self.assertEqual(github.issue_status({'projectItems': {'nodes': [{'fieldValueByName': {'name': 'Todo'}}]}}),
                         ('Todo', None))

    def test_unreadable_project_status_falls_back_to_plain_list_with_a_warning(self):
        plain = {k: v for k, v in SEARCH_NODE.items() if k != 'projectItems'}
        calls = []

        def fake(args, **_):
            query = next(a for a in args if a.startswith('query='))
            calls.append('projectItems' in query)
            if 'projectItems' in query:
                return {'data': None, 'errors': [{'type': 'INSUFFICIENT_SCOPES'}]}
            return _page([plain])
        with patch.object(github, '_gh_json', side_effect=fake):
            rows, warnings = github.assigned_issues(account='me')
        self.assertEqual(calls, [True, False])
        self.assertEqual([(r['number'], r['status']) for r in rows], [(7, None)])
        self.assertEqual(len(warnings), 1)
        self.assertIn('read:project', warnings[0])

    def test_status_fallback_restarts_paging_and_a_plain_failure_still_raises(self):
        plain = {k: v for k, v in SEARCH_NODE.items() if k != 'projectItems'}
        answers = iter([_page([SEARCH_NODE], more=True, cursor='c1'), github.GhError('boom'),
                        _page([dict(plain, number=1)], more=True, cursor='p1'), _page([dict(plain, number=2)])])

        def fake(args, **_):
            answer = next(answers)
            if isinstance(answer, Exception):
                raise answer
            return answer
        with patch.object(github, '_gh_json', side_effect=fake):
            rows, warnings = github.assigned_issues()
        # Status 를 읽던 첫 페이지는 버리고 처음부터 다시 읽는다 — 섞이거나 중복되지 않는다.
        self.assertEqual([r['number'] for r in rows], [1, 2])
        self.assertEqual(len(warnings), 1)
        with patch.object(github, '_gh_json', return_value={'errors': [{'message': 'x'}]}):
            with self.assertRaises(github.GhError):
                github.assigned_issues()

    def test_rank_uses_priority_field_then_medium(self):
        self.assertEqual(issues.rank(dict(ISSUE, priority='Urgent')), {'score': 2.0, 'source': 'priority'})
        self.assertEqual(issues.rank(ISSUE), {'score': 0.5, 'source': 'priority'})
        self.assertEqual(issues.rank(dict(ISSUE, priority=None)), {'score': 1.0, 'source': 'none'})


if __name__ == '__main__':
    unittest.main()
