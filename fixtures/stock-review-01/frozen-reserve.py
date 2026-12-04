"""Compare review reserves on one fixed, publicly verified synthetic stock patch."""

import argparse
from decimal import Decimal
import json
import os
from pathlib import Path
import runpy


ROOT = Path(__file__).resolve().parents[2]
LADDER = (2, 3)
CAP = Decimal('0.025')
stock = runpy.run_path(str(ROOT / 'fixtures/stock-review-01/one-stock.py'))
base = stock['base']
reference = runpy.run_path(str(ROOT / 'bench-stock-contract-review.py'))


class FrozenHandoff(reference['ReplaceSnapshot']):
    def repair(self, root, task, verifier, initial, *, calls, **options):
        result = super().repair(root, task, verifier, initial, calls=calls, **options)
        self.frontier.usage.calls += 1
        return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--out', type=Path)
    args = parser.parse_args()
    if args.live != (args.out is not None):
        parser.error('Use --out only in live mode')
    sandbox = base['Sandbox']()
    case, _, _, plan = base['preview'](sandbox, compare_review_compact=True, public_edge_checks=True, followup=True)
    states, _, _, _ = reference['inputs'](case, reference['DEFAULT_MANIFEST'])
    state = states['B']
    plan.update(frozen_revision=state.fingerprint, reserves=LADDER, billable_calls_max=sum(LADDER),
                series_usd_cap=str(CAP), simulated_pi=True)
    if not args.live:
        print(json.dumps({key: plan[key] for key in ('frozen_revision', 'reserves', 'billable_calls_max',
                                                     'series_usd_cap', 'simulated_pi')}))
        return
    ledger = base['SpendLedger'](ROOT / base['LEDGER'], base['GLOBAL_CAP'])
    public = []
    for path, key in base['WORKING_CHECK_FILES']:
        source = path.read_bytes()
        if stock['sha256'](source).hexdigest() != plan[key]:
            raise RuntimeError('A source used by the public control changed')
        public.append(source.decode())
    workers = reference['SpiderOnly'](sandbox)
    args.out.mkdir(mode=0o700)
    with (args.out / 'public.jsonl').open('x') as out:
        print(json.dumps({'plan': plan}), file=out, flush=True)
        client = stock['ArchivedFrontier']('anthropic', base['MODEL'], archive=None, rates=base['RATES'],
                                           usd_cap=CAP, input_bytes=base['INPUT'], output_tokens=base['OUTPUT'],
                                           timeout=base['TIMEOUT'], ledger=ledger)
        for reserve in LADDER:
            arm = {**plan, 'gamma_calls_reserved_after_pi': reserve}
            path = args.out / f'review-{reserve}.jsonl'
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, 'w', encoding='utf-8') as archive:
                client.archive = stock['ReviewArchive'](archive, case, arm)
                pi = FrozenHandoff(client, state, case.sources())
                gamma = stock['ArchivedHarness'](sandbox, client, workers, max_calls=reserve + 1,
                                                  vorace=True, profile='code', worker_policy='none', pi_repair=pi,
                                                  pi_review_reserve=reserve, review_reads_first=True,
                                                  review_compact_changes=True)
                row = base['trial'](sandbox, case, 'gamma', reserve, {'gamma': gamma}, None, workers,
                                    public, public_edge_checks=True)
            row.update(reserve=reserve, simulated_pi_calls=pi.calls)
            print(json.dumps(row), file=out, flush=True)
            if not row['work_check_pass'] or not row['oracle_pass'] or not row['intact']:
                raise RuntimeError('The fixed correct revision failed its controls')
            checked = stock['check_archive'](path, case, arm, sandbox, public)
            if set(checked['revisions']) != {state.fingerprint}:
                raise RuntimeError('The reviewed revision differs from the fixed control')
            print(json.dumps({'reserve': reserve, 'checked_archive': checked}), file=out, flush=True)
        print(json.dumps({'ledger': ledger.report(), 'usage': client.usage.report()}), file=out, flush=True)


if __name__ == '__main__':
    main()
