"""Compare native Pi repair with a shared, publicly derived starting revision."""

import argparse
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from decimal import Decimal
from inspect import signature
import json
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
base = runpy.run_path(str(ROOT / 'bench-stock-public-probe.py'))
from mygalia.harness import Verification


CAP = Decimal('0.12')
CALLS = 12
ARMS = (('manual', 0), ('quick', CALLS))
SERVICE = 'stock_reservations/service.py'
ORIGINAL = 'replay(self._state, events)'
PIVOT = 'replay(self._state.copy(), events)'
DIAGNOSTIC = 'retry_after_failure'


@dataclass(frozen=True)
class ObservedVerification(Verification):
    on_green: Callable[[dict[str, str]], None] = field(kw_only=True)

    def run(self, sandbox, root):
        workspace = base['Workspace'](root)
        before = workspace.snapshot()
        result = super().run(sandbox, root)
        if result.code == 0 and not result.timed_out and workspace.snapshot() == before:
            self.on_green(before)
        return result


def prepare(case, target, sandbox, sources):
    project, sealed = base['setup'](case, target)
    workspace = base['Workspace'](project)
    work = base['stock_work_check'](sealed, sources)
    starter = workspace.snapshot()
    earlier = work.run(sandbox, project)
    earlier_assertion = base['verification_assertion'](vars(earlier))
    if not earlier_assertion or earlier_assertion[1] != 'batch_atomicity':
        raise RuntimeError('The unmodified starter must fail the public atomicity control')
    workspace.edit(SERVICE, ORIGINAL, PIVOT)
    revision = workspace.snapshot()
    changed = {path for path in starter.keys() | revision.keys() if starter.get(path) != revision.get(path)}
    if changed != {SERVICE}:
        raise RuntimeError('Expected only the public atomicity edit on the stock service')
    current = work.run(sandbox, project)
    current_assertion = base['verification_assertion'](vars(current))
    if not current_assertion or current_assertion[1] != DIAGNOSTIC:
        raise RuntimeError('The fixed public pivot must fail the retry control')
    probe_file = base['SUITE'] / 'probes' / 'stock_reservation.py'
    probe = base['PublicProbe'](('/usr/bin/python3', '-BI', '-c', probe_file.read_text(encoding='utf-8')),
                                (DIAGNOSTIC,))
    finding = probe.run(sandbox, project, assertion=DIAGNOSTIC)
    reproduction = base['pi_public_reproduction'](workspace, finding, revision)
    startup = base['pi_repair_startup'](workspace, case.task, starter, revision, (), public_hint=reproduction)
    if not finding or not reproduction or not startup or workspace.snapshot() != revision:
        raise RuntimeError('The public retry reproduction must fit the Pi startup packet')
    return workspace, sealed, work, current, revision, case.task + startup


def run_arm(case, sandbox, frontier, sources, name, limit, plan):
    with TemporaryDirectory(prefix='gamma-stock-pi-pivot-') as name_root:
        repo, sealed, work, current, revision, task = prepare(case, Path(name_root), sandbox, sources)
        if revision != plan['pivot'] or base['sha256'](task.encode()).hexdigest() != plan['prompt_sha256']:
            raise RuntimeError('The initial revision or Pi task changed between arms')
        before = replace(frontier.usage)
        first = None
        first_revision = None

        def capture(snapshot):
            nonlocal first, first_revision
            if first is None:
                first = frontier.usage.delta(before).report()
                first_revision = snapshot

        observed = ObservedVerification(work.argv, mounts=work.mounts, timeout=work.timeout,
                                        supplemental=work.supplemental, on_green=capture)
        pi = base['PiRunner'](sandbox, frontier, calls=CALLS, timeout=CALLS * base['TIMEOUT'] + 30,
                              pi_bin=base['checked_pi'](), check_after_edit=bool(limit), automatic_check_limit=limit,
                              **({'observe_context': True} if plan.get('observe_pi_context') else {}))
        outcome = pi.repair(repo.root, task, observed, current, calls=CALLS)
        final = repo.snapshot()
        public = observed.run(sandbox, repo.root)
        scored = sealed.run(sandbox, repo.root)
        protected = {path for path in revision.keys() | final.keys()
                     if not path.endswith('.py') or base['test_path'](path)}
        intact = all(final.get(path) == revision.get(path) for path in protected) and repo.snapshot() == final
        native = outcome.native_termination
        final_digest = base['sha256'](json.dumps(final, sort_keys=True, separators=(',', ':')).encode()).hexdigest()
        return {'arm': name, 'status': outcome.status, 'intact': intact,
                'working_exit': public.code, 'sealed_exit': scored.code, 'sealed_timeout': scored.timed_out,
                'usage': outcome.frontier, 'native_termination': native,
                'final_revision_sha256': final_digest,
                'first_observed_public_green': first, 'green_matches_final': first_revision == final}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--out', type=Path)
    parser.add_argument('--observe-pi-context', action='store_true',
                        help='record Pi request sizes, shapes and usage without request text')
    args = parser.parse_args()
    if args.live != (args.out is not None):
        parser.error('Supply --out only for the live run')
    sandbox = base['Sandbox']()
    sandbox.check()
    base['checked_pi']()
    case, = base['load_suite'](base['SUITE'], [base['CASE']])
    sources = tuple(path.read_text(encoding='utf-8') for path, _ in base['WORKING_CHECK_FILES'])
    with TemporaryDirectory(prefix='gamma-stock-pi-pivot-preview-') as name:
        _, _, _, _, pivot, task = prepare(case, Path(name), sandbox, sources)
    plan = {'case': case.slug, 'model': base['MODEL'], 'provider': 'anthropic', 'arms': ARMS,
            'calls_per_arm': CALLS, 'series_usd_cap': str(CAP), 'pivot': pivot,
            'prompt_sha256': base['sha256'](task.encode()).hexdigest(), 'task_bytes': len(task.encode()),
            'product_sha256': base['product_hash'](), 'working_diagnostic': DIAGNOSTIC}
    if args.observe_pi_context:
        plan['observe_pi_context'] = True
        plan['observe_pi_context_available'] = 'observe_context' in signature(base['PiRunner']).parameters
    if not args.live:
        print(json.dumps({key: value for key, value in plan.items() if key != 'pivot'}))
        return
    if plan.get('observe_pi_context') and 'observe_context' not in signature(base['PiRunner']).parameters:
        raise ValueError('The Pi context observation option requires PiRunner(observe_context=...)')
    ledger = base['SpendLedger'](ROOT / base['LEDGER'], base['GLOBAL_CAP'])
    if Decimal(ledger.report()['remaining_usd']) < CAP:
        raise RuntimeError('Insufficient authorized campaign budget')
    frontier = base['Frontier']('anthropic', base['MODEL'], rates=base['RATES'], usd_cap=CAP,
                                input_bytes=base['INPUT'], output_tokens=base['OUTPUT'], timeout=base['TIMEOUT'],
                                ledger=ledger)
    with args.out.open('x') as out:
        print(json.dumps({'plan': plan}), file=out, flush=True)
        for arm, limit in ARMS:
            row = run_arm(case, sandbox, frontier, sources, arm, limit, plan)
            print(json.dumps(row), file=out, flush=True)
        unchanged = base['product_hash']() == plan['product_sha256']
        print(json.dumps({'usage': frontier.usage.report(), 'shared_budget': ledger.report(),
                          'product_unchanged': unchanged}), file=out, flush=True)
        if not unchanged:
            raise RuntimeError('The harness changed during this comparison')


if __name__ == '__main__':
    main()
