"""Run one stock attempt or verify the local archive of its review."""

import argparse
from contextlib import ExitStack
from decimal import Decimal
from hashlib import sha256
from inspect import signature
import json
import os
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory

root = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(root))
base = runpy.run_path(str(root / 'bench-stock-public-probe.py'))
CAP = Decimal('0.06')
REVIEW_PHASES = {'review', 'final_review', 'reconsider'}


def fingerprint(value):
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    return sha256(raw).hexdigest()


def stock_source(name):
    path = Path(name)
    return (path.as_posix() == name and len(path.parts) >= 2 and path.parts[0] == 'stock_reservations'
            and '..' not in path.parts and path.suffix == '.py' and not base['test_path'](name))


def archive_header(case, plan):
    keys = ('suite_sha256', 'oracle_sha256', 'product_sha256',
            *(key for _, key in base['WORKING_CHECK_FILES']))
    return {'version': 1, 'case': case.slug, 'task_sha256': sha256(case.task.encode()).hexdigest(),
            'inputs': {key: plan[key] for key in keys}, 'model': plan['model'],
            'reserve': plan['gamma_calls_reserved_after_pi']}


class ReviewArchive:
    def __init__(self, handle, case, plan):
        self.handle = handle
        self.workspace = None
        self.starter = {name: sha256(content).hexdigest() for name, content in case.sources().items()}
        self.revisions = set()
        self.count = 0
        self.write({'header': archive_header(case, plan)})

    def write(self, entry):
        print(json.dumps(entry, ensure_ascii=False, separators=(',', ':')), file=self.handle, flush=True)

    def prepare_revision(self):
        snapshot = self.workspace.snapshot()
        revision = fingerprint(snapshot)
        if revision not in self.revisions:
            checked = self.verifier.run(self.sandbox, self.workspace.root)
            if checked.code != 0 or checked.timed_out or self.workspace.snapshot() != snapshot:
                raise ValueError('The stock review revision is not stable and publicly verified')
            changed = {}
            for name in sorted(self.starter.keys() | snapshot.keys()):
                if self.starter.get(name) == snapshot.get(name):
                    continue
                if not stock_source(name):
                    raise ValueError('The stock revision affects protected fixture data')
                content = None if name not in snapshot else self.workspace.path(name).read_bytes()
                if content is not None and sha256(content).hexdigest() != snapshot[name]:
                    raise ValueError('The stock source changed while archiving')
                changed[name] = content.decode('utf-8') if content is not None else None
            if self.workspace.snapshot() != snapshot:
                raise ValueError('The stock revision changed before archiving the review')
            self.write({'revision': revision, 'changes': changed})
            self.revisions.add(revision)
        return revision

    def request(self, revision, phase, system, prompt, parameters):
        self.count += 1
        request = {'phase': phase, 'system': system, 'prompt': prompt, 'parameters': parameters}
        self.write({'review': self.count, 'revision': revision, 'request_sha256': fingerprint(request),
                    'request': request})
        return self.count


class ArchivedFrontier(base['Frontier']):
    def __init__(self, *args, archive, **kwargs):
        super().__init__(*args, **kwargs)
        self.archive = archive
        self.review = None

    def call(self, system, prompt, *, phase=None, **options):
        if phase in REVIEW_PHASES:
            self.review = self.archive.prepare_revision(), phase
        try:
            return super().call(system, prompt, phase=phase, **options)
        finally:
            self.review = None

    def _request(self, system, prompt, **parameters):
        if self.review is None:
            return super()._request(system, prompt, **parameters)
        request = self.archive.request(*self.review, system, prompt, parameters)
        try:
            result = super()._request(system, prompt, **parameters)
        except Exception as error:
            self.archive.write({'result': request, 'error_type': type(error).__name__})
            raise
        self.archive.write({'result': request, 'response': result[0], 'response_sha256': fingerprint(result[0])})
        return result


class ArchivedHarness(base['Harness']):
    def run(self, root, task, verifier=None, **options):
        archive = self.frontier.archive
        archive.workspace, archive.verifier, archive.sandbox = base['Workspace'](root), verifier, self.sandbox
        try:
            return super().run(root, task, verifier, **options)
        finally:
            archive.workspace = archive.verifier = archive.sandbox = None


def check_archive(path, case, plan, sandbox, public_sources):
    revisions = {}
    attempts = results = 0
    pending = False
    with path.open(encoding='utf-8') as archive:
        saved = json.loads(next(archive, '{}'))['header']
        saved_product = saved['inputs']['product_sha256']
        expected = archive_header(case, plan)
        same_product = expected['inputs']['product_sha256'] == saved_product
        expected['inputs']['product_sha256'] = saved_product
        if (not isinstance(saved_product, str) or len(saved_product) != 64
                or any(char not in '0123456789abcdef' for char in saved_product) or saved != expected):
            raise ValueError('The archive does not match the stock corpus and controls')
        for line in archive:
            entry = json.loads(line)
            if 'review' in entry:
                request = entry['request']
                attempts += 1
                if (pending or attempts > plan['calls_per_run'] or entry['review'] != attempts
                        or entry['revision'] not in revisions or request['phase'] not in REVIEW_PHASES
                        or fingerprint(request) != entry['request_sha256']
                        or len((request['system'] + request['prompt']).encode()) > plan['input_bytes']):
                    raise ValueError('Invalid archived stock review request')
                pending = True
            elif 'result' in entry:
                response = entry.get('response')
                valid_response = (set(entry) == {'result', 'response', 'response_sha256'} and isinstance(response, str)
                                  and fingerprint(response) == entry['response_sha256'])
                valid_error = set(entry) == {'result', 'error_type'} and isinstance(entry['error_type'], str)
                if not pending or entry['result'] != attempts or not (valid_response or valid_error):
                    raise ValueError('Invalid archived stock review response')
                results += 1
                pending = False
            else:
                revision, changes = entry['revision'], entry['changes']
                if (pending or revision in revisions or len(revisions) >= plan['calls_per_run']
                        or not all(stock_source(name) for name in changes)):
                    raise ValueError('Invalid archived stock source revision')
                with TemporaryDirectory(prefix='gamma-stock-archive-check-') as name:
                    project, oracle = base['setup'](case, Path(name))
                    workspace = base['Workspace'](project)
                    for relative, content in changes.items():
                        target = workspace.path(relative)
                        if content is None:
                            target.unlink()
                        else:
                            target.parent.mkdir(parents=True, exist_ok=True)
                            target.write_bytes(content.encode())
                    snapshot = workspace.snapshot()
                    if fingerprint(snapshot) != revision:
                        raise ValueError('Archived stock source fingerprint mismatch')
                    work = base['stock_work_check'](oracle, public_sources).run(sandbox, project)
                    sealed = oracle.run(sandbox, project)
                    if work.code != 0 or work.timed_out or workspace.snapshot() != snapshot:
                        raise ValueError('The restored stock revision failed the same public control')
                    revisions[revision] = {'files': len(snapshot), 'public_exit': work.code,
                                           'sealed_exit': sealed.code, 'sealed_timeout': sealed.timed_out}
    return {'revisions': revisions, 'review_requests': attempts, 'recorded_results': results,
            'same_product': same_product}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--live', action='store_true')
    mode.add_argument('--check-archive', type=Path, help='restore and check each archived revision offline')
    parser.add_argument('--out', type=Path)
    parser.add_argument('--archive', type=Path, help='write private synthetic review inputs and responses')
    parser.add_argument('--review-reserve', type=int, choices=(2, 3), default=2,
                        help='minimum Gamma review calls held back from the Pi repair')
    parser.add_argument('--observe-pi-context', action='store_true',
                        help='record Pi request sizes, shapes and usage without request text')
    args = parser.parse_args()
    if args.live != (args.out is not None):
        parser.error('Supply --out only for the live run')
    if args.archive is not None and (not args.live or args.archive.resolve() == args.out.resolve()):
        parser.error('Supply a separate --archive path only for the live run')
    sandbox = base['Sandbox']()
    case, probe, launcher, plan = base['preview'](sandbox, compare_review_compact=True, public_edge_checks=True,
                                                   followup=True)
    reserve = args.review_reserve
    plan.update(plan=[['gamma']], series_usd_cap=str(CAP), single_arm_probe=True,
                gamma_calls_reserved_after_pi=reserve)
    if args.observe_pi_context:
        plan['observe_pi_context'] = True
        plan['observe_pi_context_available'] = 'observe_context' in signature(base['PiRunner']).parameters
    if not args.live and args.check_archive is None:
        print(json.dumps(plan))
        return
    if plan.get('observe_pi_context') and 'observe_context' not in signature(base['PiRunner']).parameters:
        raise ValueError('The Pi context observation option requires PiRunner(observe_context=...)')
    sources = []
    for path, key in base['WORKING_CHECK_FILES']:
        if key in plan:
            source = path.read_text(encoding='utf-8')
            if sha256(source.encode()).hexdigest() != plan[key]:
                raise ValueError('A working check changed since preview')
            sources.append(source)
    if args.check_archive is not None:
        print(json.dumps(check_archive(args.check_archive, case, plan, sandbox, sources)))
        return
    if args.out.exists() or args.out.is_symlink():
        raise ValueError('The benchmark requires a fresh journal')
    ledger = base['SpendLedger'](root / base['LEDGER'], base['GLOBAL_CAP'])
    if Decimal(ledger.report()['remaining_usd']) < CAP:
        raise ValueError('Insufficient authorized campaign budget')
    workers = base['Workers'](sandbox, base['UPSTREAM'] / 'spider-harness',
                              base['UPSTREAM'] / 'spider-harness-tarantula-v2', model=base['WORKER'],
                              steps=base['STEPS'], timeout=base['SECONDS'], context=base['CONTEXT'])
    workers.check('spider')
    options = dict(rates=base['RATES'], usd_cap=CAP, input_bytes=base['INPUT'], output_tokens=base['OUTPUT'],
                   timeout=base['TIMEOUT'], ledger=ledger)
    with ExitStack() as stack:
        if args.archive is not None:
            descriptor = os.open(args.archive, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            handle = stack.enter_context(os.fdopen(descriptor, 'w', encoding='utf-8'))
            options['archive'] = ReviewArchive(handle, case, plan)
        frontier_type = ArchivedFrontier if args.archive is not None else base['Frontier']
        controller = ArchivedHarness if args.archive is not None else base['Harness']
        frontier = frontier_type('anthropic', base['MODEL'], **options)
        calls = base['CALLS']
        repair = base['PiRunner'](sandbox, frontier, calls=calls - reserve,
                                  timeout=(calls - reserve) * base['TIMEOUT'] + 30,
                                  pi_bin=launcher, observe_contract_reads=True,
                                  **({'observe_context': True} if plan.get('observe_pi_context') else {}))
        gamma = controller(sandbox, frontier, workers, max_calls=calls, vorace=True, profile='code',
                           worker_policy='none', pi_repair=repair, pi_review_reserve=reserve,
                           public_probe=probe, review_reads_first=True,
                           review_compact_changes=True)
        out = stack.enter_context(args.out.open('x'))
        print(json.dumps({'plan': plan}), file=out, flush=True)
        row = base['trial'](sandbox, case, 'gamma', 1, {'gamma': gamma}, None, workers,
                            sources, public_edge_checks=True)
        print(json.dumps(row), file=out, flush=True)
        unchanged = base['product_hash']() == plan['product_sha256']
        summary = {'usage': frontier.usage.report(), 'shared_budget': ledger.report(), 'product_unchanged': unchanged}
        print(json.dumps({'summary': summary}), file=out, flush=True)
        if not unchanged:
            raise RuntimeError('The harness changed during this attempt')


if __name__ == '__main__':
    main()
