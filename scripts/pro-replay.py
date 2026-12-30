"""Freeze trusted local PR checkpoints, then run one independent draft-only Pro trial."""
import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import runpy
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def freeze(source, output, body):
    from lib import github, validation
    record = json.loads(source.read_text())
    repo, number, identity = record['repo'], record['number'], record['identity']
    account = identity['account']
    meta = github.pr_meta(repo, number, account=account)
    if meta['headRefOid'] != identity['head'] and not body:
        raise SystemExit('HEAD가 달라 당시 PR 본문 파일이 필요합니다: --body')
    files = record['files']
    # This is the historical review request, not today's open/closed state or CI.
    meta = {key: meta[key] for key in ('author', 'url', 'headRefName', 'baseRefName', 'body')}
    meta.update(title=record['title'], headRefOid=identity['head'], baseRefOid=identity['base'],
                state='OPEN', isDraft=False, changedFiles=len(files),
                additions=sum(f.get('additions', 0) for f in files), deletions=sum(f.get('deletions', 0) for f in files))
    if body:
        meta['body'] = body.read_text()
    issues = github.linked_issues(repo, number, meta['title'], meta['body'], account=account, body_chars=2500)
    comments = github.file_review_comments(repo, [f['filename'] for f in files], account=account)
    runtime = record['payload'].get('runtime') or {}
    if runtime.get('sha') != identity['head'] or record['ci']['sha'] != identity['head']:
        raise SystemExit('실행 근거·CI와 HEAD가 일치하지 않습니다')
    # No old findings, verdicts, pass/fail results or model sessions in the trial input.
    request = github.last_review_request(repo, number, account, account=account)
    if not request or request.get('at') != record.get('requestedAt'):
        request = {'at': record.get('requestedAt')}
    data = dict(repo=repo, number=number, account=account, request=request,
                meta=meta, issues=issues, comments=comments, files=files, ci=record['ci'],
                obligations=validation.carry(runtime))
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True).encode()
    with output.open('xb') as stream:
        stream.write(raw)
    print(number, hashlib.sha256(raw).hexdigest())


def _prior_input(data, plan_from=None, previous_run=None):
    """Bind a legacy fixture to its original plan, or follow a genuinely earlier review."""
    from lib import validation
    meta = data['meta']
    identity = dict(account=data['account'], head=meta['headRefOid'], base=meta['baseRefOid'])
    prior = data['obligations']
    if plan_from or previous_run:
        source = plan_from or previous_run
        record = json.loads(source.read_bytes())
        old = record['identity']
        if (record['repo'] != data['repo'] or record['number'] != data['number']
                or old['account'] != identity['account']):
            raise ValueError('다른 PR 또는 계정의 평가 자료입니다')
        if previous_run:
            if old['head'] == identity['head']:
                raise ValueError('후속 커밋은 이전 검토와 HEAD가 달라야 합니다')
            return record
        if (old['head'] != identity['head'] or old['base'] != identity['base']
                or record['files'] != data['files'] or record['ci'] != data['ci']
                or record['payload']['runtime'].get('sha') != identity['head']):
            raise ValueError('실행 계획의 리비전·diff·CI가 고정한 입력과 다릅니다')
        prior = validation.carry(record['payload']['runtime'])
    return dict(identity=identity, payload={'runtime': prior})


def replay(source, output, config, *, plan_from=None, previous_run=None):
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    # Keep the trial private at its root. Docker copies host modes; 0600 input
    # files are unreadable in the capability-restricted validation container.
    os.umask(0o022)
    os.environ['REVIEW_BOT_HOME'] = str(output.resolve())
    bot = runpy.run_path(str(ROOT / 'review-bot'))
    gh, tree = bot['gh'], bot['worktree']
    cfg = bot['cfg_mod'].load(str(config))
    cfg['review']['profile'] = 'pro'
    cfg['post']['dryRun'] = True
    cfg['notify']['enabled'] = False
    raw = source.read_bytes()
    data = json.loads(raw)
    repo, number, meta = data['repo'], data['number'], data['meta']
    entry = bot['cfg_mod'].repo_entry(cfg, repo)
    if not entry or (entry.get('account') or cfg.get('account')) != data['account']:
        raise SystemExit('등록된 저장소·계정이 일치하지 않습니다')
    head, base = meta['headRefOid'], meta['baseRefOid']
    if not all(re.fullmatch('[0-9a-f]{40}', sha) for sha in (head, base)):
        raise SystemExit('고정한 커밋이 필요합니다')
    (output / 'input.sha256').write_text(hashlib.sha256(raw).hexdigest() + '\n')
    prior = _prior_input(data, plan_from, previous_run)
    bot['checkpoints'].save(repo, number, prior)
    if plan_from or previous_run:
        (output / 'prior.sha256').write_text(hashlib.sha256((plan_from or previous_run).read_bytes()).hexdigest() + '\n')

    def prepare(repo, number, local_path, env=None):
        local = Path(local_path).expanduser().resolve()
        directory = Path(tree.WT_DIR) / 'snapshot'
        directory.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(['git', 'clone', '--quiet', '--shared', '--no-checkout', str(local), str(directory)],
                       cwd=local, check=True)
        tree._git(str(directory), ['-c', 'core.hooksPath=/dev/null', 'checkout', '--detach', head])
        return str(directory), tree._git(str(directory), ['rev-parse', 'HEAD']), str(local), None

    def forbidden(*args, **kwargs):
        raise RuntimeError('평가 실행에서는 GitHub 게시가 금지됩니다')

    # Process-local input adapters. The normal checkout, publication and state are never used.
    gh._post = gh.post_review = gh.post_issue_comment = forbidden
    gh.pr_meta = lambda *a, **kw: copy.deepcopy(meta)
    gh.pr_files = lambda *a, **kw: copy.deepcopy(data['files'])
    gh.ci_evidence = lambda *a, **kw: copy.deepcopy(data['ci'])
    gh.ci_state = lambda *a, **kw: data['ci']['state']
    gh.linked_issues = lambda *a, **kw: data['issues']
    gh.file_review_comments = lambda *a, **kw: data['comments']
    gh.last_review_request = lambda *a, **kw: data['request']
    gh.review_requester = lambda *a, **kw: data['request'].get('by')
    tree.prepare = prepare
    mcp, reason = bot['_connect_repomind'](cfg)
    if reason:
        raise SystemExit(reason)
    result = bot['process_pr'](dict(repo=repo, number=number, title=meta['title']), cfg, {},
                               force=previous_run is None, mcp=mcp)
    (output / 'result.json').write_text(json.dumps(result, ensure_ascii=False))
    print(number, result.get('event'), result.get('skipped') or result.get('reason'))
    if result.get('posted') is not False or result.get('event') not in gh.EVENTS:
        raise SystemExit('초안 판정 미완료')


if __name__ == '__main__':
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='action', required=True)
    for action in ('freeze', 'run'):
        command = commands.add_parser(action)
        command.add_argument('source', type=Path)
        command.add_argument('output', type=Path)
        if action == 'freeze':
            command.add_argument('--body', type=Path)
        else:
            command.add_argument('--config', type=Path, required=True)
            prior = command.add_mutually_exclusive_group()
            prior.add_argument('--plan-from', type=Path, help='이전 형식 입력의 동일 리비전 원본 체크포인트')
            prior.add_argument('--previous-run', type=Path, help='같은 PR의 이전 커밋 검토 체크포인트')
    args = parser.parse_args()
    if args.action == 'freeze':
        freeze(args.source, args.output, args.body)
    else:
        replay(args.source, args.output, args.config, plan_from=args.plan_from, previous_run=args.previous_run)
