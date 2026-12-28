"""Keep validation obligations intact while a generated execution plan is repaired."""
import copy
import hashlib
import re


class ContractError(ValueError):
    pass


# The sandbox has no Docker daemon. Matches docker-py's missing-socket error and the
# DockerException raised by lib/docker_shim once a real API call is attempted.
DOCKER_UNAVAILABLE = re.compile(
    r"DockerException: Error while fetching server API version: \('Connection aborted\.', "
    r"FileNotFoundError|review-bot: the validation sandbox provides no Docker daemon")


BROWSER_MISSING = r"browserType\.launch: Executable doesn't exist at"


def docker_unavailable_case(case):
    return bool(DOCKER_UNAVAILABLE.search(case.get('message') or ''))


# A test that could not find an executable or a module never reached the code under
# review. Docker is excluded: the sandbox has none by design and it has its own handling.
MISSING_TOOL = re.compile(
    r"FileNotFoundError: \[Errno 2\] No such file or directory: '([\w.+-]+)'"
    r"|ModuleNotFoundError: No module named '([\w.]+)'"
    r"|\b([\w.+-]+): command not found"
    r"|\bspawnSync ([\w.+-]+) ENOENT")


def missing_tool(case):
    """The executable or module a failed case could not find, if that is why it failed."""
    if case.get('status') != 'failed':
        return None
    match = MISSING_TOOL.search(case.get('message') or '')
    name = match and next(group for group in match.groups() if group)
    return name if name and name != 'docker' else None


def missing_tools(test):
    return sorted({name for name in map(missing_tool, test.get('cases') or []) if name})


def docker_unavailable(result):
    """Every failure is the missing Docker daemon, not an assertion about the code."""
    if result.get('reportError'):
        return False
    failed = [c for c in result.get('cases') or [] if c.get('status') == 'failed']
    if failed:
        return all(docker_unavailable_case(c) for c in failed)
    return bool(DOCKER_UNAVAILABLE.search(result.get('output') or ''))


def check_id(test):
    return test.get('id') or 'test-' + hashlib.sha256(
        (test.get('name', '') + '\0' + test.get('command', '')).encode()).hexdigest()[:12]


def satisfied(test):
    if test.get('status') != 'passed':
        return False
    if not test.get('required', True) or not test.get('cases'):
        return True
    required = required_cases(test)
    passed = {c['id'] for c in test['cases'] if c['status'] == 'passed'}
    return bool(passed) and required <= passed


def executed(case):
    """A case that actually exercised this PR's code and said something about it.

    A case the suite skipped by design (pytest.skip with its reason) or one that fails
    on base for the same cause was not run against the change; it is reported, not
    required. A base failure with a different cause may be the PR's doing (#7594).
    """
    status = case.get('status')
    if status in ('passed', 'failed'):
        return True
    if status != 'baseline' or not case.get('baselineDiffers'):
        return False
    # A flag recorded before incidental differences were normalized is re-checked
    # against the kept messages, so an older run's evidence carries the same meaning.
    head, base = case.get('message'), case.get('baselineMessage')
    return not (head and base and without_incidentals(head) == without_incidentals(base))


def without_incidentals(text):
    """Object addresses, per-run temporary directory names and the middle of a value pytest
    elided with "..." differ between two runs of the same failing test; none of them says
    the cause differs."""
    text = re.sub(r' at 0x[0-9a-fA-F]+', ' at <address>', text)
    text = re.sub(r'/tmp/\S+', lambda path: re.sub(r'\d+', 'N', path.group()), text)
    return re.sub(r'\S*\.\.\.\S*', '<elided>', text)


def _unicode_case_alias(identity):
    """Pytest escapes non-ASCII parameter IDs in JUnit; keep exact IDs as primary keys."""
    if '[' not in identity or not identity.endswith(']'):
        return identity
    prefix, parameters = identity.split('[', 1)
    def decode(match):
        value = int(next(group for group in match.groups() if group), 16)
        if value < 128 or value > 0x10ffff or 0xd800 <= value <= 0xdfff:
            return match[0]
        return chr(value)
    return prefix + '[' + re.sub(r'(?<!\\)\\(?:u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8})|x([0-9a-fA-F]{2}))', decode, parameters)


def required_cases(test):
    """Case ids the test must pass: the planner's explicit scope, else every executed case."""
    cases = test.get('cases') or []
    requested = test.get('requiredCases')
    if not requested:
        return {case['id'] for case in cases if executed(case)}
    lookup, aliases = {}, {}
    for case in cases:
        for identity in (case['id'], case.get('baseId')):
            if not identity:
                continue
            lookup.setdefault(identity, set()).add(case['id'])
            aliases.setdefault(_unicode_case_alias(identity), set()).add(case['id'])
    return set().union(*(lookup.get(identity) or aliases.get(_unicode_case_alias(identity)) or {identity}
                         for identity in requested))


def browser_navigation_failed(result):
    return result.get('status') == 'failed' and bool(re.search(
        r'^app-navigation-failed:|^Error: app-navigation-failed:|^failure-url: chrome-error://chromewebdata/',
        result.get('output') or '', re.M))


def failure_kind(result, browser=False):
    if result.get('status') in ('passed', 'baseline'):
        return None
    if result.get('failureKind'):
        return result['failureKind']
    if result.get('reportError'):
        return 'plan'
    output = result.get('output') or ''
    if 'harness:' in output and 'extension-browser' in result.get('covers', []):
        return 'infrastructure'
    if browser:
        if browser_navigation_failed(result):
            return 'plan'
        if re.search(r"browserType\.launch|" + BROWSER_MISSING, output):
            return 'infrastructure'
        if re.search(r'AssertionError', output):
            return 'test'
        if re.search(r'strict mode violation|TimeoutError|is not a function|is not defined|SyntaxError', output):
            return 'plan'
    if docker_unavailable(result):
        return 'environment'
    # A test runner whose browser is not installed never reached the product.
    failed = [c for c in result.get('cases') or [] if c.get('status') == 'failed']
    if failed and all(re.search(BROWSER_MISSING, c.get('message') or '') for c in failed):
        return 'infrastructure'
    # The sandbox lacked something the test needs; the bot's setup is what has to change.
    if missing_tools(result):
        return 'plan'
    # A failure inside a test is not an infrastructure failure just because its
    # assertion/traceback mentions TimeoutError or ConnectionError.
    if any(c.get('status') == 'failed' for c in result.get('cases', [])):
        return 'test'
    if re.search(r'No test files found|No tests found|no tests ran|command not found|Failed to spawn', output, re.I):
        return 'plan'
    if re.search(r'heap out of memory|ENOTFOUND|EAI_AGAIN', output, re.I):
        return 'infrastructure'
    # 셸이 남기는 "line 1:  1054 Aborted  node …" 한 줄은 프로세스가 신호로 죽었다는 뜻이다.
    # 출력을 파일로 돌린 명령은 V8 의 heap 메시지 없이 이 줄만 남긴다(co#13756: 4GB heap 의
    # tsc 가 head·base 양쪽에서 abort). 케이스 실패 없이 죽은 명령은 제품을 판정하지 못했다.
    if re.search(r'^(?:\S+: )?line \d+:\s+\d+ (?:Aborted|Killed)\b', output, re.M):
        return 'infrastructure'
    return 'test'


def obligations(previous):
    previous = previous or {}
    saved = {}
    for test in previous.get('requirements') or (previous.get('plan') or {}).get('tests', []):
        if previous.get('requirements') or test.get('required', True):
            saved[check_id(test)] = copy.deepcopy(test)
    for test in previous.get('tests', []):
        if test.get('status') == 'failed' and failure_kind(test) == 'test':
            # Even a broad regression run cannot disappear after discovering a failure.
            saved.setdefault(check_id(test), copy.deepcopy(test))
        identity = check_id(test)
        if identity in saved and test.get('cases') and saved[identity].get('required', True):
            # Once concrete cases have been observed, selecting fewer cases is not a repair.
            # A saved list that names every observed case is the whole run, not a planner's
            # subset: it is re-derived so a designed skip or a same-cause base failure
            # recorded under an older rule does not stay required.
            listed = saved[identity].get('requiredCases')
            if listed and {c['id'] for c in test['cases']} <= set(listed):
                saved[identity].pop('requiredCases', None)
                listed = None
            observed = sorted(required_cases({'cases': test['cases']}))
            if observed:
                saved[identity]['requiredCases'] = listed or observed
    return list(saved.values())


def carry(previous):
    """What a PR must prove outlives a bot change; outcomes from older bot code do not."""
    required = obligations(previous)
    if not required:
        return None
    scenarios = ((previous or {}).get('plan') or {}).get('scenarios') or []
    return {'requirements': required, 'plan': {'scenarios': list(scenarios)}}


def command_core(command):
    """The command without environment assignments, so `export X=1 && cmd` equals `cmd`."""
    assignment = r'(export\s+)?[A-Za-z_][A-Za-z0-9_]*=\S*'
    segments = []
    for segment in re.split(r'\s*&&\s*', command.strip()):
        segment = re.sub(r'^(%s\s+)+' % assignment, '', segment).strip()
        if segment and not re.fullmatch(assignment, segment):
            segments.append(re.sub(r'\s+', ' ', segment))
    return ' && '.join(segments)


_RUNNER = r'(?:(?:pnpm|yarn|npm|bun)\s+(?:exec|dlx|run)\s+(?:--\s+)?|(?:npx|bunx|uvx|yarn)\s+|(?:uv|poetry)\s+run\s+|python3?\s+-m\s+)?'
_FORMAT_CHECKS = [r'prettier\b.*\s(--check|-c|--list-different|-l)\b',
                  r'ruff\s+format\b.*\s--(check|diff)\b',
                  r'black\b.*\s--(check|diff)\b',
                  r'isort\b.*\s(--check(-only)?|-c|--diff)\b',
                  r'biome\s+format\b(?!.*\s--write\b)',
                  r'cargo\s+fmt\b.*\s--check\b',
                  r'dprint\s+check\b']


def format_only_failure(test):
    """A failed command that only asks a formatter whether files are formatted, and was
    answered "no" (exit 1; a formatter that crashed or could not parse a file exits
    otherwise). Layout says nothing about behaviour, so an optional one is reported
    without blocking approval."""
    command = test.get('command') or ''
    if test.get('status') != 'failed' or test.get('exitCode') != 1 or re.search(r'[;|`]|\$\(', command):
        return False
    segments = [s for s in command_core(command).split(' && ') if s and not re.match(r'cd\s', s)]
    return bool(segments) and all(
        any(re.match(_RUNNER + check, segment) for check in _FORMAT_CHECKS) for segment in segments)


def repeated_plan_failures(plan, previous=None):
    """Planned commands that already failed as the bot's own command mistake, unchanged."""
    if plan.get('setup') != ((previous or {}).get('plan') or {}).get('setup'):
        return []  # The environment was repaired; the same command now runs somewhere else.
    failed = {check_id(t): t for t in (previous or {}).get('tests', [])
              if t.get('status') == 'failed' and failure_kind(t) == 'plan'}
    return [test for test in plan.get('tests', [])
            if test.get('id') in failed and
            command_core(test.get('command', '')) == command_core(failed[test['id']].get('command', '')) and
            test.get('report') == failed[test['id']].get('report')]


_PLAN_FIELDS = ('name', 'command', 'report', 'required', 'requiredCases', 'scopeReason', 'requires',
                'covers', 'scopeChecks', 'artifactPaths', 'nativeArtifact', 'ciChecks', 'ciReason', 'image')


def preserve(plan, previous=None):
    plan = copy.deepcopy(plan)
    old = {check_id(t): t for t in obligations(previous)}
    results = {check_id(t): t for t in (previous or {}).get('tests', [])}
    checks, used, extra = [], set(), []
    for test in plan['tests']:
        matches = [key for key, item in old.items() if item['command'] == test['command']]
        if not matches:
            matches = [key for key, item in old.items() if item['name'] == test['name']]
        identity = test.get('id') or (matches[0] if len(matches) == 1 else check_id(test))
        if identity in used:
            raise ContractError('테스트 id가 중복됩니다: ' + identity)
        used.add(identity)
        test['id'] = identity
        original = old.get(identity)
        if original:
            outcome = results.get(identity) or {}
            changed = any(test.get(k) != original.get(k) for k in ('command', 'report'))
            if (changed and outcome.get('status') == 'baseline' and test.get('scopeChecks')
                    and test['command'] != original['command']):
                raise ContractError('scopeChecks는 원래 명령을 유지하고 변경 범위를 검사할 별도 항목에 연결하세요: '
                                    + original['name'])
            if changed and (satisfied(outcome) or
                            (outcome.get('status') == 'failed' and failure_kind(outcome) == 'test')):
                test = {k: original[k] for k in _PLAN_FIELDS if k in original}
                test['id'] = identity
            elif changed and not test.get('repairReason'):
                # An unexplained rewrite neither replaces the obligation nor discards the
                # whole run: the original command stays, the rewrite runs beside it —
                # unless it only adds environment variables, which is the same check twice.
                if (command_core(test.get('command', '')) != command_core(original.get('command', '')) or
                        test.get('report') != original.get('report')):
                    extra.append({k: v for k, v in test.items() if k != 'id'})
                test = {k: original[k] for k in _PLAN_FIELDS if k in original}
                test['id'] = identity
            test['required'] = original.get('required', True)
            if original.get('nativeArtifact'):
                for key in ('nativeArtifact', 'ciChecks', 'ciReason'):
                    test[key] = original[key]
            if original.get('scopeChecks'):
                test['scopeChecks'] = list(dict.fromkeys(original['scopeChecks'] + test.get('scopeChecks', [])))
            if original.get('requires'):
                test['requires'] = list(dict.fromkeys(original['requires'] + test.get('requires', [])))
            if original.get('scopeReason'):
                test['scopeReason'] = original['scopeReason']
            if original.get('requiredCases'):
                test['requiredCases'] = list(dict.fromkeys(original['requiredCases'] + (test.get('requiredCases') or [])))
            else:
                test.pop('requiredCases', None)  # "all cases" cannot become a subset.
        checks.append(test)
    for test in extra:
        identity = check_id(test)
        while identity in used or identity in old:
            identity += '-rewrite'
        used.add(identity)
        checks.append(dict(test, id=identity))
    for identity, original in old.items():
        if identity not in used:
            checks.append({**{k: original[k] for k in _PLAN_FIELDS if k in original},
                           'id': identity})
    plan['tests'] = checks
    if any(t.get('required', True) for t in checks):
        plan['testsApplicable'] = True
    prior_scenarios = ((previous or {}).get('plan') or {}).get('scenarios') or []
    plan['scenarios'] = list(dict.fromkeys(plan['scenarios'] + prior_scenarios))
    required = [copy.deepcopy(t) for t in checks if t.get('required', True) or t['id'] in old]
    return plan, required
