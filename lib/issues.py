"""나에게 할당된 이슈의 정렬 점수. GitHub org 이슈 필드 Priority 만 본다.

필드가 없으면 Medium 과 같은 자리에 둔다. 상태별 묶음은 프로젝트 보드의 Status 를
그대로 쓰므로(lib/github.py) 여기서는 묶음 안에서의 순서만 정한다.
"""

PRIORITY_SCORE = {'Urgent': 2.0, 'High': 1.5, 'Medium': 1.0, 'Low': 0.5}


def rank(issue):
    """정렬에 쓰는 점수 하나와 그 출처. 앱은 이 값으로만 줄을 세운다."""
    priority = issue.get('priority')
    if priority in PRIORITY_SCORE:
        return {'score': PRIORITY_SCORE[priority], 'source': 'priority'}
    return {'score': PRIORITY_SCORE['Medium'], 'source': 'none'}
