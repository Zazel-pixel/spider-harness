"""Measure projected drafts and operator briefs on sealed enterprise cases."""

import argparse
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy
import sys
from tempfile import TemporaryDirectory


HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
SUITES = (HERE.name, 'draft-brief-holdout-02')
sys.path.insert(0, str(ROOT))
from mygalia.bancs.benchmark import compare, setup
from mygalia.bancs.campaign import GLOBAL_CAP, LEDGER, MODEL as HAIKU, checked_pi
from mygalia.draft_plan import parse_draft_plan_scope, prepare_draft_plan
from mygalia.harness import DRAFT_PLAN_SYSTEM, Harness, Verification, verification_assertion
from mygalia.bancs.holdout import load_suite
from mygalia.ledger import SpendLedger
from mygalia.models import BudgetExhausted, Frontier, check_ollama_model
from mygalia.pi import PI_REMOTE_INPUT, PiRunner
from mygalia.sandbox import Sandbox
from mygalia.workers import UPSTREAM, Workers
from mygalia.workspace import Workspace


SHARED = runpy.run_path(str(ROOT / 'bench-cross-channel.py'))
QWEN = 'qwen3:8b'
CAP = Decimal('0.24')
REMOTE_CALLS, LOCAL_CALLS = 10, 4
INPUT, OUTPUT, TIMEOUT = 8000, 2400, 75
DRAFT_PHASES = {'draft_plan', 'draft_review', 'review', 'final_review', 'reconsider'}
PROJECTION_NOTE = ('\n\nPérimètre opérateur commun. Appliquer les sections fixes déclarées, notamment le gabarit '
                   'appliqué à l’unique ligne CSV correspondant aux filtres. Réserver la rédaction aux sections '
                   'éditables et garder les sources intactes.\n')
MAIL = re.compile(rb'[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}')


class LocalDraft(Frontier):
    def call(self, system, prompt, *, phase, **options):
        if phase not in DRAFT_PHASES or self.usage.calls >= LOCAL_CALLS:
            raise BudgetExhausted('Local pilot permits draft and review calls only')
        if any(address in prompt for address in self.addresses):
            raise ValueError('A raw address reached a local request under full Cocoon')
        return super().call(system, prompt, phase=phase, **options)


def load_inputs(*, suite=HERE, public_feedback=False, policy_briefs=False):
    cases = load_suite(suite)
    manifest = json.loads((suite / 'manifest.json').read_text(encoding='utf-8'))
    entries = {entry['slug']: entry for entry in manifest['tasks']}
    product = sorted((ROOT / 'mygalia').glob('*.py'))
    files = [suite / 'manifest.json', Path(__file__).resolve(), ROOT / 'bench-cross-channel.py', *product]
    briefs = {}
    if policy_briefs:
        path = suite / 'public-policy-briefs.json'
        raw_briefs = path.read_bytes()
        expected = manifest.get('operator_briefs_sha256')
        if expected is not None and sha256(raw_briefs).hexdigest() != expected:
            raise ValueError('The public operator briefs changed after sealing')
        briefs = json.loads(raw_briefs)
        if not isinstance(briefs, dict) or briefs.keys() != entries.keys():
            raise ValueError('Each case needs one operator brief from the public policy')
        files.append(path)
    inputs = {}
    for case in cases:
        folder = suite / 'tasks' / case.slug
        paths = {label: folder / f'scope-{label}.json' for label in ('template', 'projection')}
        scopes = {label: parse_draft_plan_scope(path.read_text(encoding='utf-8')) for label, path in paths.items()}
        template, projection = scopes['template'], scopes['projection']
        before = template.get('fixed_sections', {})
        after = projection.get('fixed_sections', {})
        added = after.keys() - before.keys()
        if (len(added) != 1 or any(before.get(key) != after.get(key) for key in before)
                or not all('where' in after[key] for key in added)
                or {**template, 'fixed_sections': after} != projection):
            raise ValueError('The local arms may differ only by one projected section')
        public = folder / 'public.py'
        assets = (*paths.values(), public)
        entry = entries[case.slug]
        if {path.name: sha256(path.read_bytes()).hexdigest() for path in assets} != entry['operator_assets_sha256']:
            raise ValueError(f'The public control or operator scope changed for {case.slug}')
        files.extend(assets)
        work = Verification(('/usr/bin/python3', '-BI', '/oracle/public.py'),
                            mounts=((public, '/oracle/public.py'),), timeout=12)
        task = case.task + PROJECTION_NOTE + json.dumps(projection, ensure_ascii=False, separators=(',', ':'))
        if policy_briefs:
            brief = briefs[case.slug]
            scopes['unbriefed_projection'] = projection
            scopes['projection'] = parse_draft_plan_scope(json.dumps(projection | {'generation_brief': brief},
                                                                     ensure_ascii=False))
            task += '\n\nBrief opérateur commun pour les champs éditables.\n' + brief
        if public_feedback:
            assertions = entry['public_feedback']
            scopes = {label: parse_draft_plan_scope(json.dumps(scope | {'oracle_assertions': assertions}, ensure_ascii=False))
                      for label, scope in scopes.items()}
        inputs[case.slug] = (scopes, work, task)
    hashes = {str(path.relative_to(ROOT)): sha256(path.read_bytes()).hexdigest() for path in files}
    return cases, inputs, hashes


def starter(sandbox, work, root):
    initial = work.run(sandbox, root)
    if initial.timed_out or verification_assertion(vars(initial)) is None:
        raise RuntimeError('The public control must reject the starter with a named assertion')
    return initial


def preflight(sandbox, cases, inputs, *, paid):
    sizes = {}
    for case in cases:
        scopes, work, common_task = inputs[case.slug]
        with TemporaryDirectory(prefix='gamma-draft-transfer-preview-') as name:
            root, sealed = setup(case, Path(name))
            before = SHARED['fingerprint'](root)
            starter(sandbox, work, root)
            rejected = sealed.run(sandbox, root)
            if rejected.timed_out or verification_assertion(vars(rejected)) is None:
                raise RuntimeError('The sealed starter must fail with a named assertion')
            sizes[case.slug] = {}
            for arm, scope in scopes.items():
                prepared = prepare_draft_plan(Workspace(root), scope, common_task if paid else case.task)
                if 'generation_brief' in scope and not prepared.generation_brief_used:
                    raise ValueError(f'The {case.slug} operator brief needs a uniquely bound recipient')
                size = len((DRAFT_PLAN_SYSTEM + prepared.prompt).encode())
                if size > INPUT:
                    raise ValueError(f'The {case.slug} {arm} dossier exceeds the study input budget')
                sizes[case.slug][arm] = {'generation_bytes_before_masking': size,
                                         'editable_body_sections': list(prepared.draft_sections)}
            if SHARED['fingerprint'](root) != before:
                raise RuntimeError('Preflight changed a case source')
    return sizes


def trial(sandbox, case, arm, repeat, work, task, output, controller, native):
    with TemporaryDirectory(prefix='gamma-draft-transfer-trial-') as name:
        root, score = setup(case, Path(name))
        before = SHARED['fingerprint'](root)
        initial = starter(sandbox, work, root)
        if arm == 'pi':
            result = native.run(root, task, work, initial)
        else:
            result = controller.run(root, task, work, mode='frontier' if arm == 'frontier' and native is not None else 'gamma')
        report = result.report()
        try:
            revision = SHARED['fingerprint'](root)
            intact = SHARED['only_outputs_changed'](before, revision, {output})
        except (OSError, ValueError):
            intact = False
        public = work.run(sandbox, root) if intact else None
        sealed = score.run(sandbox, root) if intact else None
        if intact:
            intact = SHARED['fingerprint'](root) == revision
        working = intact and public.code == 0 and not public.timed_out
        correct = intact and sealed.code == 0 and not sealed.timed_out
        closed = report['status'] == 'verified' and working and correct
        settings = report['settings']
        fields = (*SHARED['PHASE_FIELDS'], 'format_reason', 'oracle_reason', 'complete_draft_review',
                  'draft_review_input_bytes')
        return {'case': case.slug, 'mode': arm, 'repeat': repeat, 'closed': closed, 'oracle_pass': correct,
                'work_check_pass': working, 'intact': intact,
                'status': 'failed' if report['status'] == 'verified' and not closed else report['status'],
                'harness_status': report['status'], 'seconds': report['seconds'], 'frontier': report['frontier'],
                'workers': [{'usage': item['usage']} for item in report['workers']],
                'draft_plan': settings.get('draft_plan'), 'route': settings.get('route'),
                'settings': {key: settings.get(key) for key in ('strategy', 'route')},
                'task_sha256': digest_text(task), 'native_termination': report['native_termination'],
                'frontier_phases': [{field: phase[field] for field in fields if field in phase}
                                    for phase in report['frontier_phases']]}


def digest_text(text):
    return sha256(text.encode()).hexdigest()


def schedule(cases, repeats, arms):
    passages = []
    for repeat in range(1, repeats + 1):
        for index, case in enumerate(cases):
            offset = (repeat - 1 + index) % len(arms)
            passages.append({'case': case.slug, 'repeat': repeat, 'arms': arms[offset:] + arms[:offset]})
    return passages


def run(sandbox, cases, inputs, plan, args):
    paid = args.live_paid
    arms = tuple(plan['arms'])
    by_case = {case.slug: case for case in cases}
    workers = Workers(sandbox, UPSTREAM / 'spider-harness', UPSTREAM / 'spider-harness-tarantula-v2',
                      model=QWEN, steps=7, timeout=120, context=8192)
    workers.check('spider', 'tarantula') if paid else workers.check('spider')
    check_ollama_model(QWEN)
    native = client = ledger = None
    suite = HERE.with_name(plan['suite'])
    local_control = 'unbriefed_projection' if args.policy_briefs else 'template'
    if paid:
        ledger = SpendLedger(ROOT / LEDGER, GLOBAL_CAP)
        if Decimal(ledger.report()['remaining_usd']) < CAP:
            raise RuntimeError('Insufficient authorized campaign budget')
        client = Frontier('anthropic', HAIKU, rates=SHARED['RATES'], usd_cap=CAP, input_bytes=INPUT,
                          output_tokens=OUTPUT, timeout=TIMEOUT, ledger=ledger)
        native = PiRunner(sandbox, client, calls=REMOTE_CALLS, timeout=REMOTE_CALLS * TIMEOUT + 30,
                          pi_bin=checked_pi())
    rows = []
    with args.out.open('x', encoding='utf-8') as journal:
        def append(value):
            print(json.dumps(value, ensure_ascii=False), file=journal, flush=True)

        append({'plan': plan})
        for passage in plan['schedule']:
            case = by_case[passage['case']]
            scopes, work, task = inputs[case.slug]
            for arm in passage['arms']:
                if client is not None and client.stopped:
                    break
                if load_inputs(suite=suite, public_feedback=args.public_feedback,
                               policy_briefs=args.policy_briefs)[2] != plan['hashes']:
                    raise RuntimeError('The inputs changed after the preflight')
                control = 'template' if paid else local_control
                scope = scopes['projection'] if arm == 'gamma' else scopes[control]
                if paid:
                    driver = Harness(sandbox, client, workers, max_calls=REMOTE_CALLS, profile='enterprise',
                                     strategy='vorace' if args.vorace else 'auto', cocoon='full',
                                     worker_policy='local' if arm == 'gamma' else 'none',
                                     draft_plan=scope if arm == 'gamma' else None)
                else:
                    local = LocalDraft('ollama', QWEN, input_bytes=INPUT, output_tokens=1200, context=8192, timeout=40)
                    local.addresses = {raw.decode() for data in case.files.values() for raw in MAIL.findall(data)}
                    driver = Harness(sandbox, local, workers, max_calls=LOCAL_CALLS, profile='enterprise',
                                     strategy='vorace', cocoon='full', worker_policy='none', draft_plan=scope)
                request = task if paid else case.task
                row = trial(sandbox, case, arm, passage['repeat'], work, request, scope['draft'], driver, native)
                rows.append(row)
                append(row)
                if client is not None and (row['frontier']['uncertain'] or row['status'] == 'provider_error'
                                           or (row['native_termination'] or {}).get('limit_reason') == 'spending'):
                    client.stopped = True
        pairs = {(passage['case'], passage['repeat']) for passage in plan['schedule']}
        summary = compare(rows, len(pairs), arms, planned_pairs=pairs)
        for arm, totals in summary['arms'].items():
            totals['work_checks_passed'] = sum(row['work_check_pass'] for row in rows if row['mode'] == arm)
        if ledger is not None:
            summary['shared_budget'] = ledger.report()
        else:
            summary.pop('target_met_in_this_sample')
            summary.pop('total_token_target_met_in_this_sample')
        append({'summary': summary})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--run-local', action='store_true')
    mode.add_argument('--live-paid', action='store_true')
    mode.add_argument('--preview-paid', action='store_true')
    parser.add_argument('--suite', choices=SUITES, default=HERE.name)
    parser.add_argument('--out', type=Path)
    parser.add_argument('--repeats', type=int, choices=(1, 2), default=1)
    parser.add_argument('--public-feedback', action='store_true', help='Use operator-declared public retry hints')
    parser.add_argument('--policy-briefs', action='store_true',
                        help='Compare projected drafts with a brief locally, or give all paid arms the same public brief')
    parser.add_argument('--vorace', action='store_true', help='Use Vorace on the paid Gamma arm')
    args = parser.parse_args()
    paid = args.live_paid or args.preview_paid
    if (args.run_local or args.live_paid) != (args.out is not None) or args.vorace and not paid:
        parser.error('Supply --out for an active run and --vorace only for the paid run')
    cases, inputs, hashes = load_inputs(suite=HERE.with_name(args.suite), public_feedback=args.public_feedback,
                                       policy_briefs=args.policy_briefs)
    sandbox = Sandbox()
    sandbox.check()
    sizes = preflight(sandbox, cases, inputs, paid=paid)
    arms = ('gamma', 'pi', 'frontier') if paid else ('gamma', 'frontier')
    mode_name = 'local_brief_comparison' if args.policy_briefs else 'local_projection_comparison'
    local_arms = {'gamma': 'projection_with_brief', 'frontier': 'projection'} if args.policy_briefs else {
        'gamma': 'projection', 'frontier': 'template',
    }
    plan = {'mode': 'haiku_comparison' if paid else mode_name, 'suite': args.suite, 'local_model': QWEN,
            'paid_model': HAIKU if paid else None, 'usd_cap': str(CAP if paid else 0), 'hashes': hashes,
            'dossiers': sizes, 'repeats': args.repeats, 'max_calls_per_arm': REMOTE_CALLS if paid else LOCAL_CALLS,
            'arms': arms, 'schedule': schedule(cases, args.repeats, arms),
            'max_passages': len(cases) * args.repeats * len(arms),
            'pi_transport_bytes': PI_REMOTE_INPUT if paid else None,
            'gamma_strategy': ('vorace' if args.vorace else 'auto') if paid else 'vorace',
            'scope': 'same projection declaration for all paid arms; sealed score after each run',
            'public_feedback': args.public_feedback,
            'policy_briefs': args.policy_briefs,
            'local_arms': None if paid else local_arms,
            'case_prompt_sha256': {case.slug: digest_text(case.task) for case in cases}}
    if args.out is None:
        print(json.dumps(plan, ensure_ascii=False, indent=2))
    else:
        run(sandbox, cases, inputs, plan, args)


if __name__ == '__main__':
    main()
