"""Merge decisions: priority describes impact; disposition describes required action."""

from lib import validation, extensions

DISPOSITIONS = ('required', 'optional', 'uncertain')


def presentation_only(finding):
    verify = finding.get('_verify') or {}
    return (finding.get('severity') == 'nit' and verify.get('impact') == 'presentation'
            and verify.get('verdict') == 'TRUE_POSITIVE' and not verify.get('error'))


def disposition(finding):
    if presentation_only(finding):
        return 'optional'
    value = finding.get('disposition')
    major = finding.get('severity') in ('blocking', 'suggestion')
    # A P1/P2 survives only with a present failure, which "optional" denies; calling it
    # optional let a P2 out as a comment (#10127). The author fixes it or says it is intended.
    if value == 'optional' and major:
        return 'uncertain'
    if value in DISPOSITIONS and str(finding.get('dispositionReason') or '').strip():
        return value
    # Old or incomplete findings never acquire permission to approve by omission.
    return 'uncertain' if finding.get('severity') in ('blocking', 'suggestion') else 'optional'


DROP_REASONS = ('duplicate', 'out-of-scope', 'speculation')


def verified_design_note(finding):
    """A design alternative (altitude) that survived adversarial verification.

    It ranks with nits, so a severity threshold meant to cut small talk also cut a
    verified security design concern before the judge saw it (#10151). It goes to the
    review body only, never inline, and never blocks an approval by itself.
    """
    verify = finding.get('_verify') or {}
    return (finding.get('severity') == 'altitude' and
            verify.get('verdict') == 'TRUE_POSITIVE' and not verify.get('error'))


def downgraded_by_verification(finding):
    """A P1/P2 the verifier confirmed as real but ranked down to P3.

    Two verifiers read the same facts about one finding and one kept it P2, the other
    made it P3; the P3 then fell under the severity threshold and vanished without a
    trace (#10127). The rank may differ between runs, the finding must not disappear:
    it goes to the judge and is posted as an optional note.
    """
    verify = finding.get('_verify') or {}
    return (finding.get('severity') == 'nit' and verify.get('verdict') == 'TRUE_POSITIVE' and
            not verify.get('error') and verify.get('severity_was') in ('blocking', 'suggestion'))


def revive_verified_nits(findings, placements, drop_reasons):
    """A verified P3 improvement or design alternative is posted as optional, not
    dropped as a matter of taste.

    Only findings that survived adversarial verification come back, and only when the
    judge dropped them for a reason other than duplication, scope or speculation.
    They become optional body notes, so they never block an approval.
    """
    revived = []
    for index, finding in enumerate(findings):
        verify = finding.get('_verify') or {}
        if presentation_only(finding):
            if placements.get(index) != 'drop' or drop_reasons.get(index) not in DROP_REASONS:
                placements[index] = 'body'
                finding.update(disposition='optional', dispositionReason=verify.get('reason') or '표현에 한정된 선택 의견입니다.')
            continue
        if (placements.get(index) != 'drop' or drop_reasons.get(index) in DROP_REASONS or
                verify.get('verdict') != 'TRUE_POSITIVE' or verify.get('error') or
                finding.get('severity') not in ('nit', 'altitude')):
            continue
        placements[index] = 'body'
        finding.update(disposition='optional', dispositionReason=(
            '반증을 통과한 설계 대안입니다. 머지를 막지 않지만 검토를 권합니다.'
            if finding.get('severity') == 'altitude' else
            '반증을 통과한 선택적 개선입니다. 현재 동작을 깨뜨리지 않아 머지를 막지 않습니다.'))
        revived.append(index)
    return revived


def blocks_merge(finding):
    """A P1/P2 the author must fix or answer before merging, confirmed or not.

    An unresolved P2 posted as a comment leaves the merge open; the author has to
    either fix it or show it is intended, and a change request is what asks for that.
    """
    return finding.get('severity') in ('blocking', 'suggestion') and disposition(finding) in ('required', 'uncertain')


def finding_block(event, findings):
    actions = [disposition(f) for f in findings]
    if event == 'APPROVE' and any(a != 'optional' for a in actions):
        return '머지 전 수정 또는 확인이 필요한 지적이 남아 있어 승인하지 않습니다.'
    if event == 'REQUEST_CHANGES' and 'required' not in actions and not any(blocks_merge(f) for f in findings):
        return '재현 조건과 영향이 확인된 수정 필요 지적이 없어 사람 확인으로 남깁니다.'
    return ''


def artifact_checks(payload):
    """A planned content comparison must pass and the judge must confirm its scope."""
    evidence = payload.get('runtime') or {}
    ci = payload.get('ci_evidence') or {}
    if evidence.get('status') != 'complete' or not evidence.get('sha') or evidence['sha'] != ci.get('sha'):
        return {}
    tests = {t['id']: t for t in evidence.get('tests', []) if t.get('id')}
    # A reproducible native build proves the bytes, but the Linux runner cannot
    # establish target-OS behaviour. Require the separately mapped green OS job.
    from lib.runtime import ci_replaces
    meta = {'headRefOid': evidence['sha'], '_ci_evidence': ci}
    native_runs = {t['nativeArtifact'] for t in tests.values() if t.get('nativeArtifact')
                   and t.get('source') == 'ci' and t.get('status') == 'passed' and ci_replaces(meta, t)}
    verified = {}
    # Fixed bot-owned package commands compare all file bytes, independently of the judge.
    for check in evidence.get('requiredChecks', []):
        if check.get('kind') != extensions.PACKAGE:
            continue
        expected = extensions.spec(check)
        test = tests.get(expected['id']) or {}
        if (test.get('command') == expected['command'] and test.get('required', True)
                and test.get('source') != 'ci' and validation.satisfied(test)):
            for path in expected.get('artifactPaths', []):
                verified[path] = test['name']
    for path, test_id in (payload.get('artifactEvidence') or {}).items():
        test = tests.get(test_id) if isinstance(test_id, str) else None
        if not path.lower().endswith('.zip') and path not in native_runs:
            continue
        if (test and path in (test.get('artifactPaths') or []) and test.get('required', True)
                and test.get('source') != 'ci' and validation.satisfied(test)
                and all(c.get('status') == 'passed' for c in test.get('cases', []))):
            verified[path] = test.get('name') or test_id
    return verified


def coverage_block(payload):
    coverage = payload.get('coverage') or {}
    unavailable = coverage.get('unavailable') or []
    verified = artifact_checks(payload) if unavailable else {}
    missing = [item if isinstance(item, str) else item.get('path') or '?' for item in unavailable
               if not isinstance(item, dict) or item.get('reason') != '바이너리 diff' or item.get('path') not in verified]
    if missing:
        return '검토 근거가 없는 변경 파일 — ' + ', '.join(missing)

    errors = payload.get('errors') or []
    exceptions = payload.get('coverageExceptions') or {}
    tasks = (payload.get('_meta') or {}).get('agents') or {}
    for error in errors:
        tag = error.split(':', 1)[0]
        exception = exceptions.get(tag) or {}
        if not isinstance(exception, dict):
            return '보완 검토 근거 형식이 올바르지 않습니다.'
        covered_by = exception.get('coveredBy') or []
        if (not exception.get('reason') or not isinstance(covered_by, list) or not covered_by or
                any(not isinstance(t, str) for t in covered_by) or
                any(t not in tasks or tasks[t].get('error') or tasks[t].get('salvaged')
                    for t in covered_by)):
            return '실패한 리뷰의 필수 검토 범위를 보완하지 못해 승인하지 않습니다.'
    if coverage and not coverage.get('complete') and not errors and not (
            unavailable and coverage.get('planned') and coverage.get('planned') == coverage.get('completed')
            and coverage.get('integrationPlanned') == coverage.get('integrationCompleted')):
        return '미완료 검토 범위가 있어 승인하지 않습니다.'
    return ''


def decision(judge_event, final_event, findings, payload, reason='', guard='', ci=None,
             environment=None, judge_failed=False):
    """Machine-readable explanation of the final decision, including every known blocker."""
    from lib import runtime
    reasons = []
    def add(code, message, source):
        reasons.append({'code': code, 'message': message, 'source': source})
    if environment and not environment['ok']:
        add('ENVIRONMENT_UNAVAILABLE', environment['reason'], 'preflight')
    for action, code, label in [('required', 'DEFECT', '머지 전 수정 필요'),
                                ('uncertain', 'HUMAN_REVIEW', '사람 확인 필요')]:
        group = [f for f in findings if disposition(f) == action]
        if group:
            add(code, '%s %d건: %s' % (label, len(group), ', '.join(f.get('title', '') for f in group)), 'finding')
    if ci in ('pending', 'failure'):
        add('CI_PENDING' if ci == 'pending' else 'CI_FAILED',
            'CI가 진행 중입니다.' if ci == 'pending' else 'CI가 실패했습니다.', 'ci')
    missing = coverage_block(payload)
    if missing:
        add('REVIEW_INCOMPLETE', missing, 'review')
    missing = runtime.approval_block(payload.get('runtime'))
    if missing:
        add('VALIDATION_INCOMPLETE', missing, 'runtime')
    if judge_failed:
        add('JUDGE_FAILED', guard or '최종 판정을 생성하지 못했습니다.', 'judge')
    if guard and not reasons:
        add('POLICY_GUARD', guard, 'policy')
    if final_event == 'COMMENT' and not reasons:
        add('HUMAN_REVIEW', reason or '최종 판단에 사람의 확인이 필요합니다.', 'judge')
    return {'judgeEvent': judge_event, 'finalEvent': final_event, 'judgeReason': reason,
            'summary': guard or (reasons[0]['message'] if reasons and final_event != judge_event else reason) or reason,
            'reasons': reasons}


def revise_decision(previous, final_event, code, message, source):
    result = dict(previous or {}, finalEvent=final_event, summary=message)
    result['reasons'] = [r for r in result.get('reasons', []) if r['code'] != code]
    result['reasons'].append({'code': code, 'message': message, 'source': source})
    return result
