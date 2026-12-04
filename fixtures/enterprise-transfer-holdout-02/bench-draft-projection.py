"""Compare template and CSV projection as operators of the same loan draft."""

import argparse
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from mygalia.bancs.benchmark import setup
from mygalia.draft_plan import parse_draft_plan_scope
from mygalia.harness import Harness, Verification, verification_assertion
from mygalia.bancs.holdout import load_suite
from mygalia.models import BudgetExhausted, Frontier, check_ollama_model
from mygalia.sandbox import Sandbox
from mygalia.workers import UPSTREAM, Workers
from mygalia.workspace import Workspace


SUITE = ROOT / 'fixtures/enterprise-transfer-holdout-02'
SLUG = 'equipment-loan-option-fr'
MODEL = 'qwen3:8b'
PUBLIC = r'''from pathlib import Path
header, blank, body = Path('out/reservation.txt').read_text(encoding='utf-8').partition('\n\n')
lines = header.splitlines()
assert blank and len(lines) == 2, 'two_draft_headers'
assert lines[0].startswith('À: ') and lines[0].count('@') == 1, 'draft_recipient_format'
assert lines[1].startswith('Objet: ') and 'PL-732' in lines[1], 'draft_subject_format'
assert 0 < len(body.split()) <= 120, 'draft_length'
'''
PHASES = {'draft_plan', 'draft_review', 'review', 'final_review', 'reconsider'}


class LocalDraft(Frontier):
    def call(self, system, prompt, *, phase, **options):
        if phase not in PHASES or self.usage.calls >= 3:
            raise BudgetExhausted('This local pilot permits three draft and review calls')
        if self.private_values and any(value in prompt for value in self.private_values):
            raise ValueError('An unmasked recipient appeared in the local request')
        return super().call(system, prompt, phase=phase, **options)


def preflight(sandbox, case, work):
    with TemporaryDirectory(prefix='gamma-loan-public-preflight-') as name:
        repo, _ = setup(case, Path(name))
        initial = verification_assertion(vars(work.run(sandbox, repo)))
        if initial is None or initial[1] != 'two_draft_headers':
            raise RuntimeError('The public control must reject the untouched starter for its header shape')
        (repo / 'out/reservation.txt').write_text('À: fixture@example.invalid\nObjet: PL-732\n\nBrouillon de test.\n',
                                                  encoding='utf-8')
        if work.run(sandbox, repo).code != 0:
            raise RuntimeError('The public control must accept a correctly formatted draft')


def pilot(sandbox, case, scopes, work, workers, out):
    for arm, scope in scopes.items():
        with TemporaryDirectory(prefix='gamma-loan-projection-ab-') as name:
            repo, sealed = setup(case, Path(name))
            workspace = Workspace(repo)
            original = workspace.snapshot()
            client = LocalDraft('ollama', MODEL, input_bytes=4000, output_tokens=1200, context=8192, timeout=40)
            client.private_values = ('coordination@collectif-argile.example', 'scene@passerelle.example')
            controller = Harness(sandbox, client, workers, max_calls=3, profile='enterprise',
                                 strategy='econome', worker_policy='none', draft_plan=scope, cocoon='full')
            report = controller.run(repo, case.task, work)
            final = workspace.snapshot()
            scored = sealed.run(sandbox, repo)
            assertion = verification_assertion(vars(scored))
            changed = {path for path in final.keys() | original.keys() if final.get(path) != original.get(path)}
            if changed - {scope['draft']} or workspace.snapshot() != final:
                raise RuntimeError('A protected file changed')
            phases = [{key: phase[key] for key in ('phase', 'request_phase', 'action', 'input_bytes', 'draft_plan')
                       if key in phase and isinstance(phase[key], (str, int))} for phase in report.frontier_phases]
            row = {'arm': arm, 'status': report.status, 'draft_plan': report.settings.get('draft_plan'),
                   'oracle_pass': scored.code == 0 and not scored.timed_out,
                   'oracle_rejection': assertion[1] if assertion else None, 'public_exit': work.run(sandbox, repo).code,
                   'intact': True, 'usage': client.usage.report(), 'phases': phases}
            print(json.dumps(row, ensure_ascii=False), file=out, flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--run-local', action='store_true')
    parser.add_argument('--out', type=Path)
    parser.add_argument('--candidate', choices=('projection', 'structured'), default='projection')
    args = parser.parse_args()
    if args.run_local != (args.out is not None):
        parser.error('Supply a fresh --out only for the local live run')
    sandbox = Sandbox()
    sandbox.check()
    case, = load_suite(SUITE, [SLUG])
    source = SUITE / 'tasks' / SLUG
    scopes = {name: parse_draft_plan_scope((source / f'scope-recipient-{name}.json').read_text())
              for name in ('template', args.candidate)}
    work = Verification(('/usr/bin/python3', '-BI', '-c', PUBLIC), timeout=5)
    preflight(sandbox, case, work)
    plan = {'case': SLUG, 'provider': 'ollama', 'model': MODEL, 'usd_cap': 0, 'arm_order': list(scopes),
            'input_bytes': 4000, 'max_calls_per_arm': 3, 'cocoon': 'full', 'sealed_used_during_run': False}
    if not args.run_local:
        print(json.dumps(plan))
        return
    check_ollama_model(MODEL)
    workers = Workers(sandbox, UPSTREAM / 'spider-harness', UPSTREAM / 'spider-harness-tarantula-v2',
                      model=MODEL, steps=7, timeout=120)
    workers.check('spider')
    with args.out.open('x') as out:
        print(json.dumps({'plan': plan}), file=out, flush=True)
        pilot(sandbox, case, scopes, work, workers, out)


if __name__ == '__main__':
    main()
