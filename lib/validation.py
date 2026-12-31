"""Keep validation obligations intact while a generated execution plan is repaired."""
import copy
import hashlib
import re
import ast
from pathlib import Path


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
    if not test.get('required', True):
        return True
    if not test.get('cases'):
        return not test.get('requiredCases')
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


# Recognize literal probe writes, not a filename mentioned in a runner's arguments.
# Shell expansion beyond a simple path variable is deliberately not inferred.
_PROBE_WRITE = re.compile(
    r"""(?:^|&&)[ \t]*cat[ \t]*>[ \t]*["']?([\w./$-]+)["']?[ \t]*<<[ \t]*["']?(\w+)["']?[ \t]*\n"""
    r'(?s:(.*?))^\2$', re.M)


def _probe_sources(script):
    for match in _PROBE_WRITE.finditer(script):
        path, _, source = match.groups()
        if path.startswith('$'):
            assignment = re.compile(rf"""^{re.escape(path[1:])}=["']?([\w./-]+)["']?$""", re.M)
            values = assignment.findall(script, 0, match.start())
            if len(values) != 1:
                continue
            path = values[0]
        yield path, source


def _node_collection_error(case):
    path, _, name = case.get('id', '').partition('::')
    # Vitest reports a file, not a test, when setup failed before collection.
    return (path == name and path.endswith(('.ts', '.tsx', '.js', '.jsx'))
            and re.fullmatch(r'(?:ReferenceError: )?window is not defined', case.get('message') or ''))


def generated_probes(command, setup=''):
    return [{'path': path, 'sourceSha256': hashlib.sha256(source.encode()).hexdigest()}
            for script in (command, setup) for path, source in _probe_sources(script)]


def _case_trace(case, result):
    if case.get('traceback'):
        return case['traceback']
    output = result.get('output') or ''
    name = case.get('id', '').split('::')[-1]
    header = re.search(r'^_{3,}\s+(?:ERROR at setup of )?' + re.escape(name) + r'\s+_{3,}\s*$', output, re.M)
    if header:
        tail = output[header.end():]
        end = re.search(r'^_{3,}\s|^=+\s+(?:short test summary|ERRORS|FAILURES)', tail, re.M)
        return tail[:end.start()] if end else tail
    failures = [c for c in result.get('cases') or [] if c.get('status') in ('failed', 'baseline')]
    return output if len(failures) == 1 else ''


def _seed_statement(source, tree, statement):
    """Include SQL held in local/global variables, not unrelated product functions."""
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    def scope(node):
        while node in parents:
            node = parents[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                return node
        return tree
    owner = scope(statement)
    definitions = {}
    for node in ast.walk(tree):
        if isinstance(node, (ast.Assign, ast.AnnAssign)) and node.end_lineno < statement.lineno:
            if scope(node) not in (owner, tree):
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name):
                    old = definitions.get(target.id)
                    if old is None or node.lineno > old.lineno:
                        definitions[target.id] = node
    parts, pending, seen = [ast.get_source_segment(source, statement) or ''], [statement], set()
    while pending:
        for node in ast.walk(pending.pop()):
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load) and node.id not in seen:
                seen.add(node.id)
                definition = definitions.get(node.id)
                if definition:
                    parts.append(ast.get_source_segment(source, definition) or '')
                    pending.append(definition)
    return '\n'.join(parts)


def _expects_exception(tree, statement):
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    node = statement
    while node in parents:
        if isinstance(node, ast.Try) and node.handlers:
            return True
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if any(isinstance(call, ast.Call) and
                       ((isinstance(call.func, ast.Attribute) and call.func.attr == 'raises')
                        or (isinstance(call.func, ast.Name) and call.func.id == 'raises'))
                       for call in ast.walk(item.context_expr)):
                    return True
        node = parents[node]
    return False


def _orm_fixture(source, tree, statement):
    """A generated add/add_all -> flush before assertions is fixture preparation."""
    parents = {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}
    def owner(node):
        while node in parents:
            node = parents[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return node
        return None
    function = owner(statement)
    if function is None:
        return None
    earlier = [node for node in ast.walk(function) if owner(node) is function
               and getattr(node, 'lineno', statement.lineno) < statement.lineno]
    if any(isinstance(node, ast.Assert) for node in earlier):
        return None
    value = statement.value if isinstance(statement, ast.Expr) else None
    call = value.value if isinstance(value, ast.Await) else value
    if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
            and call.func.attr in ('flush', 'commit')):
        return None
    receiver = ast.dump(call.func.value)
    added = [node for node in earlier if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
             and node.func.attr in ('add', 'add_all') and ast.dump(node.func.value) == receiver]
    if not added:
        return None
    seed = max(added, key=lambda node: node.lineno)
    if any(isinstance(node, ast.Call) and node.lineno > seed.end_lineno for node in earlier):
        return None  # A product mutation between seeding and flush is not fixture proof.
    return (ast.get_source_segment(source, seed) or '') + '\n' + (ast.get_source_segment(source, statement) or '')


def _application_frames(trace):
    frames = re.findall(r'(?:File ["\']([^"\']+)["\'], line (\d+)|(?:^|\n)\s*([\w./-]+\.py):(\d+)(?::|\b))', trace)
    return [(a or c, int(b or d)) for a, b, c, d in frames
            if not re.search(r'(?:site-packages/|^/(?:usr|opt)/|(?:^|/)(?:importlib|asyncio)/)', a or c)]


def _setup_database_failure(case, result, setup):
    message = case.get('message') or ''
    if not ((case.get('failurePhase') == 'setup' or message.startswith('failed on setup with '))
            and re.search(r'InvalidCatalogNameError|database "[^"]+" does not exist', message)
            and not re.search(r'\bAssertionError\b', message)):
        return False
    trace = _case_trace(case, result)
    frames = _application_frames(trace)
    if not frames:
        return False
    path, _ = frames[-1]
    if re.search(r'(?:^|/)test_zz_review_[\w-]+\.py$', path):
        return bool(_generated_probe_failure(dict(case, traceback=trace), result.get('command') or '', setup))
    # Imported repository fixtures are environment preparation, not product calls.
    return bool(re.search(r'(?:^|/)(?:conftest|test_[\w-]+)\.py$', path)
                and re.search(r'\b(?:create_async_engine|create_engine|connect|begin)\s*\(', trace))


def _generated_probe_failure(case, command, setup):
    """Only direct setup operations in a literal generated file are harness evidence."""
    message = case.get('message') or ''
    constraint = re.search(r'CheckViolation|violates check constraint|CHECK constraint failed', message, re.I)
    missing_database = re.search(r'(?:database "[^"]+" does not exist|InvalidCatalogNameError)', message)
    if not constraint and not missing_database:
        return None
    trace = case.get('traceback') or ''
    # Pytest's short and long traceback formats both retain file:line frames.
    local = _application_frames(trace)
    if not local:
        return None
    frame, line = local[-1]
    for script in (command, setup):
        for path, source in _probe_sources(script):
            if not re.search(r'(?:^|/)test_zz_review_[\w-]+\.py$', path):
                continue
            if not (('/' + frame).endswith('/' + path) or ('/' + path).endswith('/' + frame)):
                continue
            try:
                tree = ast.parse(source)
            except SyntaxError:
                continue
            statements = [node for node in ast.walk(tree) if isinstance(node, ast.stmt)
                          and not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                          and node.lineno <= line <= getattr(node, 'end_lineno', node.lineno)]
            if not statements:
                continue
            statement = min(statements, key=lambda node: node.end_lineno - node.lineno)
            if _expects_exception(tree, statement):
                continue
            operation = ast.get_source_segment(source, statement) or ''
            text = _seed_statement(source, tree, statement)
            # A call into the product is deliberately not evidence, even with the same
            # exception. Require the generated statement itself to seed SQL/connect.
            if constraint:
                direct = re.search(r'\b(?:execute|executemany)\s*\(', operation) and re.search(
                    r'\b(?:INSERT\s+INTO|insert\s*\()', text, re.I)
                fixture = _orm_fixture(source, tree, statement)
                if fixture:
                    direct, text = True, fixture
                kind, reason = 'plan', 'generated fixture inserts a row violating a CHECK constraint before product assertions'
            else:
                direct = re.search(r'\b(?:create_async_engine|create_engine|connect|begin|asyncpg\.connect)\s*\(', operation)
                kind, reason = 'infrastructure', 'generated setup connects to a database that was not provisioned'
            if direct:
                return {'failureKind': kind, 'path': path, 'line': line,
                        'source': text[:1500], 'reason': reason}
    return None


def reclassify(evidence):
    """Refresh saved evidence from retained execution/source facts, not cached labels."""
    setup = (evidence.get('plan') or {}).get('setup') or ''
    baseline = evidence.get('baseline') or {}
    records = list(evidence.get('tests') or []) + list(baseline.get('tests') or [])
    for test in records:
        command = test.get('command') or ''
        probes = generated_probes(command, setup)
        if probes:
            test['generatedProbes'] = probes
        if probes and test.get('reportArtifact') and any(
                c.get('status') in ('failed', 'baseline') and (
                    not c.get('traceback') or (len(c['traceback']) >= 12000
                        and '[traceback truncated; application frames]' not in c['traceback']))
                for c in test.get('cases') or []):
            # Older checkpoints kept only the JUnit message. Recover actual retained
            # frames, never infer generated provenance from the filename alone.
            artifact = Path(test['reportArtifact'])
            try:
                if not artifact.is_symlink() and artifact.is_file() and artifact.stat().st_size <= 8_000_000:
                    from lib.runtime import parse_junit
                    retained = {c['id']: c for c in parse_junit(artifact.read_bytes())}
                    for case in test.get('cases') or []:
                        old = retained.get(case['id']) or {}
                        if case.get('message') == old.get('message'):
                            for field in ('traceback', 'failurePhase'):
                                if field in old:
                                    case[field] = old[field]
            except (OSError, ValueError, SyntaxError):
                pass  # No source frames means no fixture attribution, not a guess.
        for case in test.get('cases') or []:
            trace = _case_trace(case, test)
            proof = _generated_probe_failure(dict(case, traceback=trace), command, setup)
            if proof:
                if trace and not case.get('traceback'):
                    case['traceback'] = trace[-12000:]
                case['probeFailure'] = proof
                case['failureKind'] = proof['failureKind']
                if case.get('status') == 'baseline':
                    case['status'] = 'failed'
                    case.pop('baselineDiffers', None)
                    case.pop('baselineMessage', None)
        original = test.get('status')
        kind = failure_kind(dict(test, status='failed') if original == 'baseline' else test, setup=setup)
        if kind:
            test['failureKind'] = kind
            if original == 'baseline' and kind != 'test' and (
                    test.get('output') or test.get('cases') or test.get('reportError')
                    or test.get('exitCode') in (137, 134, -9, -6)):
                test['status'] = 'failed'
                test.pop('baselineDiffers', None)
                test.pop('baselineMessage', None)
                if test.get('baseline') is not None:
                    test['baseline']['comparable'] = False
        if any(c.get('status') == 'failed' for c in test.get('cases') or []):
            test['status'] = 'failed'
    by_id = {check_id(test): test for test in baseline.get('tests') or []}
    for test in evidence.get('tests') or []:
        base = by_id.get(check_id(test))
        base_kind = (base or {}).get('failureKind') or (test.get('baseline') or {}).get('failureKind')
        if base_kind in ('plan', 'infrastructure', 'environment'):
            if test.get('status') == 'baseline':
                test['status'] = 'failed'
            test.pop('baselineDiffers', None)
            test.pop('baselineMessage', None)
            for case in test.get('cases') or []:
                if case.get('status') == 'baseline':
                    case['status'] = 'failed'
                    case.pop('baselineDiffers', None)
                    case.pop('baselineMessage', None)
            if test.get('baseline') is not None:
                test['baseline']['failureKind'] = base_kind
                test['baseline']['comparable'] = False
    return evidence


def _probe_error(case, command, setup):
    if _generated_probe_failure(case, command, setup):
        return True
    identity, message = case.get('id', ''), case.get('message') or ''
    if (re.search(r'(?:^|[./])test_zz_review_\w+(?:\.py)?::', identity)
            and re.match(r'^(?:ValueError|RuntimeError): [A-Z][A-Z0-9_]+ must be set\b', message)):
        return True
    duplicate = re.fullmatch(r"TypeError: (\w+)\(\) got multiple values for argument '(\w+)'", message)
    if not duplicate and not _node_collection_error(case):
        return False
    module = identity.partition('::')[0]
    for script in (command, setup):
        for path, source in _probe_sources(script):
            if duplicate:
                # A product API with the same exception is not a broken fixture.
                target = module.removesuffix('.py').replace('.', '/') + '.py'
                if not ('/' + path).endswith('/' + target):
                    continue
                helper, argument = duplicate.groups()
                if re.search(rf'(?m)^\s*(?:async\s+)?def\s+{helper}\s*\([^)]*\b{argument}\b', source):
                    return True
            elif (('/' + path).endswith('/' + module)
                  and re.search(r'@vitest-environment\s+node\b', source)):
                return True
    return False


def failure_kind(result, browser=False, *, setup=''):
    if result.get('status') in ('passed', 'baseline'):
        return None
    output = result.get('output') or ''
    failed = [c for c in result.get('cases') or [] if c.get('status') == 'failed']
    if not failed and result.get('exitCode') in (137, 134, -9, -6):
        return 'infrastructure'
    if failed and all(_setup_database_failure(c, result, setup) for c in failed):
        return 'infrastructure'
    if failed:
        proofs = [_generated_probe_failure(dict(c, traceback=_case_trace(c, result)),
                                           result.get('command') or '', setup) for c in failed]
        if all(proofs):
            return 'infrastructure' if any(p['failureKind'] == 'infrastructure' for p in proofs) else 'plan'
        if any(re.search(r'\bAssertionError\b|^assert\b', c.get('message') or '') for c in failed):
            return 'test'
    if result.get('failureKind') and result['failureKind'] != 'test':
        return result['failureKind']
    if result.get('reportError'):
        return 'plan'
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
    # A product failure in the same report must still block command replacement.
    if failed:
        if all(missing_tool(c) or _probe_error(dict(c, traceback=_case_trace(c, result)),
                                             result.get('command') or '', setup) for c in failed):
            return 'plan'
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


_PLAN_FIELDS = ('name', 'command', 'report', 'required', 'requiredCases', 'scopeReason', 'requires',
                'covers', 'impactCases', 'scopeChecks', 'artifactPaths', 'nativeArtifact', 'ciChecks', 'ciReason', 'image')


def _test_spec(test):
    return {k: test[k] for k in ('id', 'repairReason', *_PLAN_FIELDS) if k in test}


def _rejected_impacts(previous):
    return {key for key, proof in (previous.get('impactProofs') or {}).items()
            if proof.get('verified') is False}


def _unbind_rejected(test, rejected):
    if rejected.intersection(test.get('covers', [])):
        test['covers'] = [k for k in test['covers'] if k not in rejected]
    if rejected.intersection(test.get('impactCases', {})):
        test['impactCases'] = {k: v for k, v in test['impactCases'].items() if k not in rejected}


def obligations(previous):
    previous = reclassify(previous) if previous else {}
    saved = {}
    for test in previous.get('requirements') or []:
        spec = copy.deepcopy(_test_spec(test))
        if test.get('confirmedCases'):
            spec['confirmedCases'] = True
        saved[check_id(test)] = spec
    plan = previous.get('plan') or {}
    setup = plan.get('setup') or ''
    for test in plan.get('tests') or []:
        if isinstance(test, dict) and test.get('required', True) and check_id(test) not in saved:
            saved[check_id(test)] = copy.deepcopy(_test_spec(test))
    for test in previous.get('tests', []):
        identity = check_id(test)
        if identity not in saved and test.get('status') == 'failed' and failure_kind(test, setup=setup) == 'test':
            # Even a broad regression run cannot disappear after discovering a failure.
            saved[identity] = copy.deepcopy(_test_spec(test))
        if identity in saved and test.get('cases') and saved[identity].get('required', True):
            spec = saved[identity]
            listed = spec.get('requiredCases')
            # Older whole-run snapshots included unexecuted skips. Migrate once;
            # a later skip does not undo an obligation confirmed in an earlier run.
            if (listed and not spec.get('confirmedCases') and not spec.get('scopeReason')
                    and {c['id'] for c in test['cases']} == set(listed)):
                spec.pop('requiredCases')
                listed = None
            if not listed or not spec.get('scopeReason'):
                observed = {c['id'] for c in test['cases'] if executed(c) and not (
                    c['status'] == 'failed' and _probe_error(c, test.get('command') or '', setup))}
                if observed:
                    spec['requiredCases'] = sorted(observed.union(listed or ()))
    # Keep the required command and observed cases. A rejected claim must be
    # rebound to an actual assertion, not locked to the same unrelated case.
    rejected = _rejected_impacts(previous)
    for test in saved.values():
        if rejected:
            _unbind_rejected(test, rejected)
        if test.get('requiredCases'):
            # Automatic whole-run scopes must include even a binding missing from
            # a partial report. Never turn an unscoped run into just its bindings.
            bindings = [v for k, v in test.get('impactCases', {}).items() if k.startswith('reg-')]
            if bindings:
                test['requiredCases'] = list(dict.fromkeys(test['requiredCases'] + bindings))
            test['confirmedCases'] = True
    return list(saved.values())


def _replay_plan(previous):
    # A frozen checkpoint can itself pass through carry again. Only a complete
    # collection supplies a new plan; neither path ever supplies outcomes.
    plan = previous.get('replayPlan') if 'status' not in previous else (
        previous.get('plan') if previous['status'] == 'complete' else None)
    if (not isinstance(plan, dict) or not isinstance(plan.get('tests'), list)
            or not all(isinstance(t, dict) for t in plan['tests'])
            or not all(isinstance(plan.get(k), str) for k in ('setup', 'start', 'browser'))
            or not all(isinstance(plan.get(k), bool) for k in ('testsApplicable', 'visualApplicable'))):
        return None
    fields = ('setup', 'start', 'browser', 'services', 'databaseSetup', 'testsApplicable', 'visualApplicable',
              'scenarios', 'limitations', 'notes', 'unrelatedImpacts', 'visualCiChecks', 'visualCiReason')
    replay = {k: plan[k] for k in fields if k in plan}
    replay['tests'] = [_test_spec(test) for test in plan['tests']]
    return copy.deepcopy(replay)


def _visual_required(previous):
    return (previous.get('visualApplicable') is True
            or (previous.get('plan') or {}).get('visualApplicable') is True)


def carry(previous):
    """What a PR must prove outlives a bot change; outcomes from older bot code do not."""
    from lib import impact

    previous = previous or {}
    required = obligations(previous)
    impacts = impact.retained(previous)
    plan = previous.get('plan') or {}
    scenarios = plan.get('scenarios') or []
    replay = _replay_plan(previous)
    visual = _visual_required(previous)
    if not required and not impacts and not scenarios and not visual and not replay:
        return None
    result = {'requirements': required, 'plan': {'scenarios': list(scenarios)}}
    if visual:
        result['plan']['visualApplicable'] = True
    if replay:
        result['replayPlan'] = replay
    if plan.get('unrelatedImpacts'):
        result['plan']['unrelatedImpacts'] = copy.deepcopy(plan['unrelatedImpacts'])
    if impacts:
        result['impactRequirements'] = copy.deepcopy(impacts)
    rejected = _rejected_impacts(previous)
    if rejected:
        for stored in (result['plan'], replay or {}):
            for key in rejected:
                stored.get('unrelatedImpacts', {}).pop(key, None)
            for test in stored.get('tests', []):
                _unbind_rejected(test, rejected)
    return result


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
              if t.get('status') == 'failed' and failure_kind(t, setup=plan.get('setup') or '') == 'plan'}
    return [test for test in plan.get('tests', [])
            if test.get('id') in failed and
            command_core(test.get('command', '')) == command_core(failed[test['id']].get('command', '')) and
            test.get('report') == failed[test['id']].get('report')]


def preserve(plan, previous=None):
    prior_plan = (previous or {}).get('plan') or {}
    if _visual_required(previous or {}) and plan.get('visualApplicable') is not True:
        raise ContractError('기존 화면 검증을 생략할 수 없습니다. visualApplicable=true와 브라우저 계획을 유지하세요.')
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
                            (outcome.get('status') == 'failed'
                             and failure_kind(outcome, setup=prior_plan.get('setup') or '') == 'test')):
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
            impacts = [c for c in original.get('covers', []) if c.startswith('reg-')]
            if impacts:
                test['covers'] = list(dict.fromkeys(impacts + test.get('covers', [])))
                if original.get('impactCases'):
                    # A repair may add a case but must not silently substitute a weaker one.
                    test['impactCases'] = {**test.get('impactCases', {}), **original['impactCases']}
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
    prior_scenarios = prior_plan.get('scenarios') or []
    plan['scenarios'] = list(dict.fromkeys((plan.get('scenarios') or []) + prior_scenarios))
    required = [copy.deepcopy(t) for t in checks if t.get('required', True) or t['id'] in old]
    for test in required:
        if test.get('requiredCases'):
            test['confirmedCases'] = True
    return plan, required
