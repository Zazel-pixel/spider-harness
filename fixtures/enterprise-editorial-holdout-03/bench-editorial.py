#!/usr/bin/env python3
"""Paired Haiku / Gamma / Pi benchmark on two linked editorial deliverables."""

import argparse
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import runpy
from secrets import token_hex
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
HERE = Path(__file__).resolve().parent
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT))

from mygalia import pi as pi_module
from mygalia.bancs.benchmark import compare, setup
from mygalia.bancs.campaign import GLOBAL_CAP, LEDGER, MODEL, PI_VERSION, checked_pi
from mygalia.harness import Verification
from mygalia.bancs.holdout import load_suite
from mygalia.ledger import SpendLedger
from mygalia.models import Frontier, ModelError
from mygalia.pi import PI_REMOTE_INPUT
from mygalia.sandbox import Sandbox

shared = runpy.run_path(str(ROOT / 'bench-cross-channel.py'))
SUITE = ROOT / 'fixtures' / 'enterprise-editorial-holdout-03'
SLUG = 'water-damage-service-reply-fr'
OUTPUTS = frozenset({'out/reponse.eml', 'out/memo.md'})
LABELS = ('source_integrity', 'output_scope', 'mail_structure', 'memo_structure', 'output_structure')
SCHEDULE = shared['SCHEDULE']
ARMS = shared['ARMS']
CALLS, INPUT, OUTPUT, TIMEOUT = (shared[key] for key in ('CALLS', 'INPUT', 'OUTPUT', 'TIMEOUT'))
CAP = Decimal('0.12')
RATES = shared['RATES']


def digest(value):
    return sha256(value).hexdigest()


def write_private(path, data):
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600), 'wb') as stream:
        stream.write(data)


def sources():
    case, = load_suite(SUITE, [SLUG])
    launcher = checked_pi()
    product = {path.relative_to(ROOT).as_posix(): digest(path.read_bytes())
               for path in (ROOT / 'mygalia').rglob('*') if path.is_file() and path.suffix in {'.py', '.ts'}}
    hashes = {'suite': digest((SUITE / 'manifest.json').read_bytes()), 'task': digest(case.task.encode()),
              'oracle': digest(case.oracle().encode()), 'public_check': digest((HERE / 'public_check.py').read_bytes()),
              'sources': {name: digest(raw) for name, raw in case.files.items()}, 'pi': digest(launcher.read_bytes()),
              'product': digest(shared['compact'](product)), 'wrapper': digest(Path(__file__).read_bytes()),
              'shared_runner': digest((ROOT / 'bench-cross-channel.py').read_bytes())}
    if case.category != 'enterprise' or not OUTPUTS <= case.files.keys():
        raise ValueError('Unexpected fixture scope')
    return case, launcher, hashes


def working_check(directory, hashes):
    expected = directory / 'editorial_sources.json'
    expected.write_bytes(shared['compact']({name: checksum for name, checksum in hashes['sources'].items()
                                            if name not in OUTPUTS}))
    return Verification(('/usr/bin/python3', '-BI', '/oracle/public_check.py'), timeout=12, public_assertions=LABELS,
                        mounts=((HERE / 'public_check.py', '/oracle/public_check.py'),
                                (expected, '/oracle/editorial_sources.json')))


class PreviewFrontier(shared['BailFrontier']):
    def __init__(self, task, route):
        # Empty scope enables exact structured task matching for the full prompt.
        super().__init__(base_task=task, task=task, scope={})
        self.route = route
        self.routing_request = None

    def store(self, phase, raw, output, *, has_scope=True):
        expected = 1200 if self.route == 'econome' else OUTPUT
        if (self.requests or not has_scope or output != expected or
                b'/oracle/check.py' in raw or b'oracles/' in raw):
            raise RuntimeError(f'Initial {phase} request violated scope or output limits')
        self.requests.append({'phase': phase, 'input_bytes': len(raw), 'wire_sha256': digest(raw),
                              'output_cap': output})

    def call(self, system, prompt, *, phase, **options):
        if phase != 'route':
            return super().call(system, prompt, phase=phase, **options)
        raw = (system + prompt).encode()
        if (self.route is None or self.routing_request is not None or len(raw) > 2400 or
                options.get('output_tokens') != 256 or b'/oracle/' in raw or b'oracles/' in raw):
            raise RuntimeError('Unexpected routing prompt in preview')
        self.routing_request = {'phase': phase, 'input_bytes': len(raw), 'wire_sha256': digest(raw),
                                'output_cap': 256, 'simulated_decision': self.route}
        self.usage.calls += 1
        return json.dumps({'mode': self.route, 'reason': 'Offline routing simulation'})


def preflight(sandbox, case, launcher, work, hashes):
    sandbox.check()
    requests = {}
    checks = (('gamma', 'vorace'), ('gamma', 'econome'), ('pi', None), ('frontier', None))
    for arm, route in checks:
        with TemporaryDirectory(prefix='gamma-editorial-preview-') as scratch:
            root, _scorer = setup(case, Path(scratch))
            before = shared['fingerprint'](root)
            initial = shared['check_starter'](sandbox, work, root)
            fake = PreviewFrontier(case.task, route)
            if arm == 'pi':
                with patch.object(pi_module.HTTP, 'open', side_effect=fake.pi_open):
                    report = shared['pi_for'](sandbox, fake, launcher).run(root, case.task, work, initial)
                bailed = report.status == 'provider_error'
            else:
                gamma = shared['controllers'](sandbox, fake, None)[arm]
                try:
                    gamma.run(root, case.task, work, mode=arm)
                except shared['PreviewBail']:
                    bailed = True
                else:
                    bailed = False
            if not bailed or len(fake.requests) != 1 or shared['fingerprint'](root) != before:
                raise RuntimeError(f'{arm} did not reach one simulated endpoint while preserving the original files')
            if route is None:
                requests[arm] = fake.requests[0]
            else:
                requests.setdefault(arm, {})[route] = {'route': fake.routing_request, 'work': fake.requests[0]}
    if sources()[2] != hashes:
        raise RuntimeError('Product or sealed case changed during preview')
    return {'suite': str(SUITE), 'case': SLUG, 'provider': 'anthropic', 'model': MODEL, 'pi_version': PI_VERSION,
            'planned_passages': 6, 'schedule': SCHEDULE, 'gamma_strategy': 'auto', 'profile': 'enterprise',
            'worker_policy': 'none', 'cocoon': 'false', 'same_task': True, 'calls_per_passage': CALLS,
            'output_tokens_per_call': OUTPUT, 'input_bytes': INPUT, 'pi_transport_bytes': PI_REMOTE_INPUT,
            'provider_timeout_seconds': TIMEOUT, 'series_usd_cap': str(CAP), 'shared_usd_cap': str(GLOBAL_CAP),
            'working_check': 'public structure and source integrity', 'sealed_score': 'separate, run only after the trial returns',
            'blind_review': 'optional two-file packets are separate from usage and automated scores', 'hashes': hashes,
            'offline_requests': requests}


def run_trial(sandbox, case, arm, repeat, drivers, native, work, blind):
    with TemporaryDirectory(prefix='gamma-editorial-work-') as scratch:
        root, score = setup(case, Path(scratch))
        before = shared['fingerprint'](root)
        initial = shared['check_starter'](sandbox, work, root)
        result = (native.run(root, case.task, work, initial) if arm == 'pi'
                  else drivers[arm].run(root, case.task, work, mode=arm)).report()
        try:
            after = shared['fingerprint'](root)
            intact = shared['only_outputs_changed'](before, after, OUTPUTS)
        except (OSError, ValueError):
            intact = False
        public = work.run(sandbox, root) if intact else None
        sealed = score.run(sandbox, root) if intact else None
        if intact:
            intact = shared['fingerprint'](root) == after
        accepted = intact and public.code == 0 and not public.timed_out
        correct = intact and sealed.code == 0 and not sealed.timed_out
        closed = result['status'] == 'verified' and accepted and correct
        sample = None
        if blind is not None and intact and all(after[name] != before[name] for name in OUTPUTS):
            try:
                blobs = {name: (root / name).read_bytes() for name in OUTPUTS}
                for data in blobs.values():
                    data.decode('utf-8')
            except UnicodeError:
                blobs = {}
            if blobs:
                sample = token_hex(8)
                packet = blind / sample
                packet.mkdir(mode=0o700)
                for name, data in blobs.items():
                    write_private(packet / Path(name).name, data)
        fields = shared['PHASE_FIELDS']
        return {'case': case.slug, 'mode': arm, 'repeat': repeat, 'closed': closed, 'oracle_pass': correct,
                'work_check_pass': accepted, 'intact': intact, 'working_exit': None if public is None else public.code,
                'sealed_exit': None if sealed is None else sealed.code, 'harness_status': result['status'],
                'status': 'failed' if result['status'] == 'verified' and not closed else result['status'],
                'seconds': result['seconds'], 'frontier': result['frontier'], 'workers': [],
                'native_termination': result['native_termination'],
                'frontier_phases': [{field: phase[field] for field in fields if field in phase}
                                    for phase in result['frontier_phases']]}, sample


def run_live(sandbox, case, launcher, work, plan, output, blind):
    ledger = SpendLedger(ROOT / LEDGER, GLOBAL_CAP)
    start = ledger.report()
    if Decimal(start['remaining_usd']) < CAP or sources()[2] != plan['hashes']:
        raise RuntimeError('Study inputs changed or shared ledger remaining budget is too low')
    client = Frontier('anthropic', MODEL, rates=RATES, usd_cap=CAP, input_bytes=INPUT, output_tokens=OUTPUT,
                      timeout=TIMEOUT, ledger=ledger)
    drivers = shared['controllers'](sandbox, client, None)
    native = shared['pi_for'](sandbox, client, launcher)
    rows = []
    with output.open('x', encoding='utf-8') as journal:
        append = lambda value: print(json.dumps(value, ensure_ascii=False), file=journal, flush=True)
        mapping = None if blind is None else output.with_name(output.name + '.blind-map.jsonl')
        if blind is not None:
            blind.mkdir(mode=0o700)
            write_private(mapping, b'')
        append({'plan': plan, 'shared_budget_before': start})
        for repeat, schedule in enumerate(SCHEDULE, 1):
            for arm in schedule:
                if client.stopped or sources()[2] != plan['hashes']:
                    break
                row, sample = run_trial(sandbox, case, arm, repeat, drivers, native, work, blind)
                rows.append(row)
                append(row)
                if mapping is not None:
                    with mapping.open('a', encoding='utf-8') as stream:
                        print(json.dumps({'sample': sample, 'mode': arm, 'repeat': repeat}), file=stream)
                print(repeat, arm, row['status'], row['frontier']['tokens'], file=sys.stderr, flush=True)
                if (row['frontier']['uncertain'] or row['status'] == 'provider_error' or
                        (row['status'] == 'budget' and not row['frontier']['calls']) or
                        (row['native_termination'] or {}).get('limit_reason') == 'spending'):
                    client.stopped = True
        summary = compare(rows, 2, ARMS, planned_pairs={(case.slug, 1), (case.slug, 2)})
        summary.update(shared_budget=ledger.report(), usage=client.usage.report(),
                       artefacts_unchanged=sources()[2] == plan['hashes'])
        if not summary['artefacts_unchanged']:
            summary.update(target_met_in_this_sample=False, total_token_target_met_in_this_sample=False)
        append({'summary': summary})
    print(json.dumps(summary, indent=2))
    return int(not (summary['all_planned_runs_recorded'] and summary['artefacts_unchanged']))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument('--preview', action='store_true')
    mode.add_argument('--live', action='store_true')
    parser.add_argument('--out', type=Path)
    parser.add_argument('--blind-dir', type=Path)
    args = parser.parse_args()
    if args.live != (args.out is not None) or (args.blind_dir is not None and not args.live):
        parser.error('--live requires --out and can also take --blind-dir')
    destinations = [path for path in (args.out, args.blind_dir) if path is not None]
    if args.blind_dir is not None:
        destinations.append(args.out.with_name(args.out.name + '.blind-map.jsonl'))
    for path in destinations:
        if (path.exists() or path.is_symlink() or not path.parent.is_dir() or
                any(path.resolve().is_relative_to(ROOT / section) for section in ('mygalia', 'fixtures'))):
            parser.error('Output paths must be fresh and outside the product and fixture')
    if len({path.resolve() for path in destinations}) != len(destinations):
        parser.error('Use different paths for the journal, blind directory and mapping')
    try:
        case, launcher, hashes = sources()
        sandbox = Sandbox()
        with TemporaryDirectory(prefix='gamma-editorial-check-') as scratch:
            work = working_check(Path(scratch), hashes)
            plan = preflight(sandbox, case, launcher, work, hashes)
            if args.preview:
                print(json.dumps(plan, indent=2))
                return 0
            return run_live(sandbox, case, launcher, work, plan, args.out, args.blind_dir)
    except (OSError, KeyError, ModelError, RuntimeError, ValueError) as error:
        print(f'Editorial comparison: {error}', file=sys.stderr)
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
