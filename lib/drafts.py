"""Reconcile pending review drafts against confirmed GitHub PR state."""
import json
import os
import time

from lib import config, github, policy, store

EVENTS = ('APPROVE', 'COMMENT', 'REQUEST_CHANGES')
LABEL = {'APPROVE': '승인', 'COMMENT': '코멘트', 'REQUEST_CHANGES': '변경 요청'}
# 코멘트는 승인도 차단도 아니다 — 사람이 이어서 봐야 한다는 것을 게시 본문 맨 위에 적는다.
HUMAN_CHECK_NOTE = ('> 🙋 **사람 확인 필요** — 이 리뷰는 승인도 변경 요청도 아닌 코멘트입니다. '
                    '사람 리뷰어가 직접 확인한 뒤 판단해 주세요.')


def reconcile(cfg, locked=False):
    pending = [d for d in store.pending_drafts() if config.repo_entry(cfg, d['repo'])]
    if not pending:
        return []
    if not locked and not store.acquire_lock():
        return []
    errors = []
    try:
        for draft in pending:
            repo, number = draft['repo'], draft['number']
            entry = config.repo_entry(cfg, repo)
            account = entry.get('account') or cfg.get('account')
            try:
                meta = github._gh_json(['pr', 'view', str(number), '--repo', repo,
                                        '--json', 'state'], account=account)
                if meta.get('state') not in ('MERGED', 'CLOSED'):
                    continue
                # 게시가 이 초안을 쓰고 있으면 건드리지 않는다 — 다음에 다시 본다.
                with store.pr_lock(repo, number) as owned:
                    if not owned:
                        continue
                    path = store.draft_payload_path(repo, number)
                    # A newer draft must never be archived using an older snapshot.
                    with open(path, encoding='utf-8') as source:
                        if json.load(source) != draft:
                            continue
                    archive = os.path.join(store.DRAFTS, 'archived')
                    os.makedirs(archive, exist_ok=True)
                    name = '%s-%s-%s.json' % (os.path.basename(path)[:-5],
                                             meta['state'].lower(), time.time_ns())
                    os.rename(path, os.path.join(archive, name))
            except FileNotFoundError:
                continue
            except (github.GhError, OSError, ValueError) as exc:
                errors.append('초안 상태 확인 실패 (%s#%s): %s' % (repo, number, str(exc)[:200]))
    finally:
        if not locked:
            store.release_lock()
    return errors


def set_event(repo, number, event):
    """Rewrite a pending draft's review event before it is published.

    The judge's verdict is kept under ``override`` so the user can return to it,
    and the decision chain records HUMAN_OVERRIDE so the run history says who
    chose the final event. The body and inline comments stay as they were made;
    ``at`` is untouched so the app does not announce the draft again.
    """
    if event not in EVENTS:
        raise ValueError('지원하지 않는 이벤트: %s (%s)' % (event, ', '.join(EVENTS)))
    path = store.draft_payload_path(repo, number)
    with open(path, encoding='utf-8') as source:
        draft = json.load(source)
    current = draft.get('event') or 'COMMENT'
    if event == current:
        return draft
    override = draft.get('override')
    if override and override.get('from') == event:
        draft.update(event=event, reason=override.get('reason'), decision=override.get('decision'))
        draft.pop('override', None)
        if draft.get('intent') != event:
            draft.pop('intent', None)   # 봇의 결론으로 돌아갔다 — 다음 재리뷰에 넘길 방향이 없다
    else:
        if not override:
            override = {'from': current, 'reason': draft.get('reason'),
                        'decision': draft.get('decision'),
                        'at': time.strftime('%Y-%m-%dT%H:%M:%S')}
            draft['override'] = override
        message = '사용자가 판정(%s) 대신 %s(으)로 게시하기로 했습니다.' % (
            LABEL[override['from']] if override['from'] in LABEL else override['from'], LABEL[event])
        previous = draft.get('decision') or {
            'judgeEvent': current, 'finalEvent': current,
            'summary': draft.get('reason') or '', 'reasons': []}
        draft['decision'] = policy.revise_decision(previous, event, 'HUMAN_OVERRIDE', message, 'user')
        draft['reason'] = message
        draft['event'] = event
    if event != 'COMMENT':
        _mark_human_check(draft, False)   # 승인·변경 요청은 그 자체가 결론이다
    _save(path, draft)
    _rewrite_report_header(store.draft_path(repo, number), event, bool(draft.get('humanCheck')))
    return draft


def set_human_check(repo, number, on):
    """코멘트로 나갈 초안의 본문 맨 위에 "사람 확인 필요" 안내를 넣거나 뺀다.

    승인·변경 요청 초안에는 붙이지 않는다 — 그 둘은 봇 소유자 이름으로 내는 결론이라
    "사람이 확인해야 한다" 는 말과 맞지 않는다.
    """
    path = store.draft_payload_path(repo, number)
    with open(path, encoding='utf-8') as source:
        draft = json.load(source)
    event = draft.get('event') or 'COMMENT'
    if on and event != 'COMMENT':
        raise ValueError('사람 확인 안내는 코멘트로 게시할 초안에만 붙일 수 있습니다 (지금: %s)'
                         % LABEL.get(event, event))
    if bool(draft.get('humanCheck')) == bool(on):
        return draft
    _mark_human_check(draft, on)
    _save(path, draft)
    _rewrite_report_header(store.draft_path(repo, number), event, bool(on))
    return draft


def _mark_human_check(draft, on):
    body = draft.get('body') or ''
    if body.startswith(HUMAN_CHECK_NOTE):
        body = body[len(HUMAN_CHECK_NOTE):].lstrip('\n')
    if on:
        draft['humanCheck'] = True
        body = HUMAN_CHECK_NOTE + ('\n\n' + body if body else '')
    elif 'humanCheck' not in draft:
        return
    else:
        draft.pop('humanCheck')
    draft['body'] = body


def _save(path, draft):
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as target:
        json.dump(draft, target, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def read_pending(repo, number):
    try:
        with open(store.draft_payload_path(repo, number), encoding='utf-8') as source:
            draft = json.load(source)
    except (OSError, ValueError):
        return {}
    return draft if isinstance(draft, dict) else {}


def user_intent(repo, number):
    """대기 중인 초안에 사람이 고른 게시 방식이 있으면 그 이벤트, 없으면 None.

    봇의 판정을 그대로 둔 초안이면 따를 사람의 방향이 없다. 재리뷰가 이어받은
    방향(`intent`)도 사람이 고른 것이므로 다음 재리뷰에 다시 넘긴다.
    """
    draft = read_pending(repo, number)
    if not (draft.get('override') or draft.get('intent')):
        return None
    event = draft.get('event')
    return event if event in EVENTS else None


def _rewrite_report_header(path, event, human_check=False):
    """Keep the human-readable .md in step with the event and note that will be posted."""
    try:
        with open(path, encoding='utf-8') as source:
            lines = source.readlines()
    except OSError:
        return
    if not lines or not lines[0].startswith('<!-- event:'):
        return
    lines[0] = '<!-- event: %s -->\n' % event
    if len(lines) > 1 and lines[1].rstrip('\n') == HUMAN_CHECK_NOTE:
        del lines[1:3 if len(lines) > 2 and not lines[2].strip() else 2]
    if human_check:
        lines[1:1] = [HUMAN_CHECK_NOTE + '\n', '\n']
    with open(path, 'w', encoding='utf-8') as target:
        target.writelines(lines)
