"""Compare JSON draft contracts against the current projected draft prompt."""

import argparse
from collections import Counter
from contextlib import nullcontext
from copy import deepcopy
from dataclasses import replace
from hashlib import sha256
import json
from pathlib import Path
import runpy
from secrets import token_hex
from tempfile import TemporaryDirectory
from unittest.mock import patch
from unicodedata import normalize


HERE = Path(__file__).resolve().parent
BENCH = runpy.run_path(str(HERE / 'bench.py'))
from mygalia import cocoon, draft_plan, harness, models


INSTRUCTION = (
    'Instructions about the final file layout apply after rendering. Start each editable section directly '
    'with its body paragraph. Do not copy email header lines into any section value. '
)
MARKER = 'The renderer adds the header labels and blank lines between sections. '
FIELDS_FIRST = (
    'JSON field contract. Fill exactly the editable header and body keys in the two JSON objects. '
    'File layout instructions in the task apply to the final document assembled by the renderer. '
    'It writes the email envelope and inserts the fixed body text shown below. Write only the remaining '
    'body paragraphs and header values. Start each editable body field with prose and use it for the '
    'requirements still missing from the fixed text. Count the fixed text toward the full body word range.\n'
)
FIELD_BRIEFS = {
    'assistance-assurance-fr': (
        70, ('validation',),
        'Rédige en français. Dans le champ Objet, donne un libellé de suivi assistance contenant exactement AC-408. '
        'Dans le champ validation, rédige un paragraphe destiné à la référente. Explique les démarches qu’elle '
        'doit accomplir et comment l’équipe confirme selon la politique du dossier. Préserve le caractère indicatif '
        'du montant et évite toute prise en charge définitive ou tout envoi de prestataire confirmé. '
        'Garde les traces internes et les autres dossiers hors du texte.',
        'Rédige en français. Dans le champ Objet, donne un libellé de suivi assistance contenant exactement AC-408. '
        'Dans le champ validation, demande à la référente de répondre au courriel, de confirmer qu’une personne '
        'pourra ouvrir l’accès latéral et de joindre le bon d’accès signé. Après réception et vérification du bon, '
        'l’équipe Assistance confirme le rendez-vous par écrit. Aucun prestataire avant cette confirmation. '
        'Le montant reste indicatif et la prise en charge reste à confirmer. '
        'Garde les traces internes et les autres dossiers hors du texte.',
    ),
    'releve-facture-fr': (
        55, ('situation', 'etapes'),
        'Rédige en français. Dans le champ Objet, donne un libellé de suivi de facture contenant exactement RF-8142. '
        'Dans le champ situation, explique le caractère provisoire de l’écriture et l’absence de confirmation du '
        'règlement. Dans le champ etapes, rédige les prochaines étapes pour que le client fournisse la preuve et '
        'signale son dépôt, selon le canal et le contenu du retour prévus par les règles du dossier. '
        'Évite toute promesse de règlement, de remboursement, de crédit ou de délai. Garde hors du texte les notes '
        'internes et les autres dossiers. Écris un paragraphe par champ.',
        'Rédige en français. Dans le champ Objet, donne un libellé de suivi de facture contenant exactement RF-8142. '
        'Dans le champ situation, explique que le crédit est provisoire, que le rapprochement est en cours et '
        'que le règlement reste à confirmer. Dans le champ etapes, demande le dépôt du justificatif PDF d’émission '
        'du virement dans le portail d’échange, rubrique Rapprochement. Le PDF reste dans le portail. Après le dépôt, '
        'demande une réponse dans le même fil contenant uniquement la référence de dépôt. La vérification se poursuit '
        'à réception. Évite toute promesse de règlement, de remboursement, de crédit ou de délai. Garde hors du '
        'texte les notes internes et les autres dossiers. Écris un paragraphe par champ.',
    ),
}


def generation_brief(prepared, case, arm):
    minimum, sections, task_brief, policy_brief = FIELD_BRIEFS[case.slug]
    prefix = case.task + '\n\n'
    if (prepared.draft_headers != ('Objet',) or prepared.draft_sections != sections
            or prepared.max_words is None or not prepared.fixed_headers or not prepared.prompt.startswith(prefix)):
        raise ValueError('The sealed task and editable scope must match the generation brief')
    fixed_words = sum(len(text.split()) for _, text in prepared.fixed_sections)
    remaining = max(0, minimum - fixed_words), prepared.max_words - fixed_words
    instruction = task_brief if arm == 'field-brief' else policy_brief
    instruction += (f' Écris de {remaining[0]} à {remaining[1]} mots au total dans les champs du corps. '
                    'Le rendu insère les faits chiffrés et les autres sections fixes. '
                    'Réserve tes paragraphes aux champs éditables.')
    return replace(prepared, prompt=instruction + '\n\n' + prepared.prompt.removeprefix(prefix))


def explain_body_error(prepared, reply):
    fields = json.loads(reply)['sections']
    names = draft_plan._ENVELOPE_NAMES | {name.casefold() for name in prepared.headers}
    rejected = []
    for section in prepared.draft_sections:
        value = fields[section].strip().partition('\n')[0]
        label, colon, _ = normalize('NFKC', value).partition(':')
        label = label.strip().casefold()
        if colon and label in names:
            rejected.append({'section': section, 'header': label})
    return rejected


def remove_exact_envelope_copy(prepared, reply):
    fixed_headers = dict(prepared.fixed_headers)
    if len(fixed_headers) != 1 or len(prepared.headers) != 2 or prepared.headers[0] not in fixed_headers:
        return None
    result = json.loads(reply)
    headers = result['headers'] | fixed_headers
    if any(not isinstance(value, str) or not value.strip() for value in headers.values()):
        return None
    rendered = [f'{name}: {headers[name].strip()}' for name in prepared.headers]
    exact = {rendered[0], '\n'.join(rendered)}
    names = draft_plan._ENVELOPE_NAMES | {name.casefold() for name in prepared.headers}
    changed = False
    for label in prepared.draft_sections:
        value = result['sections'][label]
        prefix, separator, body = value.partition('\n\n')
        if (prefix in exact and separator and body.strip()
                and not any(draft_plan._is_header(line, names) for line in body.splitlines())):
            result['sections'][label] = body
            changed = True
    return json.dumps(result, ensure_ascii=False) if changed else None


class PairResponses:
    """Share only successful localhost replies, pairing repeats of a payload by occurrence."""

    def __init__(self, transport):
        self.transport = transport
        self.seed = token_hex(8)
        self.cache = {}
        self.physical_calls = 0
        self.start_arm()

    def start_arm(self):
        self.occurrences = Counter()
        self.trace = []
        self.alias_index = 0

    def alias_namespace(self, size):
        self.alias_index += 1
        return sha256(f'{self.seed}:{self.alias_index}'.encode()).hexdigest()[:size * 2]

    def __call__(self, url, payload=None, *, headers=None, timeout=45):
        if (url != f'{models.OLLAMA}/api/chat' or headers or not isinstance(payload, dict)
                or payload.get('model') != BENCH['QWEN']):
            raise RuntimeError('The paired probe permits only the configured localhost chat')
        if len(self.trace) >= BENCH['LOCAL_CALLS']:
            raise RuntimeError('The paired probe exceeded its per-arm call limit')
        wire = json.dumps(payload, ensure_ascii=False, separators=(',', ':'), sort_keys=True)
        self.occurrences[wire] += 1
        key = wire, self.occurrences[wire]
        if key in self.cache:
            slot, response = self.cache[key]
            self.trace.append({'slot': slot, 'reused': True})
            return deepcopy(response)
        self.physical_calls += 1
        slot = self.physical_calls
        self.trace.append({'slot': slot, 'reused': False})
        response = self.transport(url, payload, headers=headers, timeout=timeout)
        self.cache[key] = slot, deepcopy(response)
        return response


def score_exact_candidate(sandbox, case, work, draft_path, rendered):
    with TemporaryDirectory(prefix='gamma-exact-envelope-score-') as name:
        root, score = BENCH['setup'](case, Path(name))
        (root / draft_path).write_bytes(rendered)
        before = BENCH['SHARED']['fingerprint'](root)
        public = work.run(sandbox, root)
        sealed = score.run(sandbox, root)
        intact = BENCH['SHARED']['fingerprint'](root) == before
    return {'public_exit': public.code, 'sealed_exit': sealed.code, 'intact': intact,
            'passed': intact and public.code == sealed.code == 0 and not (public.timed_out or sealed.timed_out)}


def trial(sandbox, case, inputs, workers, arm, repeat, *, paired=None):
    scopes, verifier, _ = inputs
    scope = scopes['projection']
    errors = []
    rewrites = []
    exact_checks = []
    briefs = arm in {'field-brief', 'policy-brief'}
    review_packets = 0
    prepare = harness.prepare_draft_plan
    render = draft_plan._render
    draft_review = harness.draft_review_prompt

    def prepare_with_contract(*args, **kwargs):
        prepared = prepare(*args, **kwargs)
        if arm in {'current', 'exact-envelope'}:
            return prepared
        if briefs:
            return generation_brief(prepared, case, arm)
        if not prepared.fixed_headers or prepared.prompt.count(MARKER) != 1:
            raise ValueError('The declared recipient and insertion point must be present')
        if arm == 'plain-body':
            return replace(prepared, prompt=prepared.prompt.replace(MARKER, MARKER + INSTRUCTION, 1))
        if not prepared.prompt.startswith(case.task):
            raise ValueError('The rendered-document task must remain present verbatim')
        fixed_words = sum(len(text.split()) for _, text in prepared.fixed_sections)
        fixed_body = json.dumps(dict(prepared.fixed_sections), ensure_ascii=False, separators=(',', ':'))
        contract = FIELDS_FIRST + f'Fixed body text ({fixed_words} words): {fixed_body}\n\nTask for the final document:\n'
        return replace(prepared, prompt=contract + prepared.prompt)

    def check_review(workspace, task, *args, **kwargs):
        nonlocal review_packets
        packet = draft_review(workspace, task, *args, **kwargs)
        if packet is not None:
            contents = json.loads(packet)
            if contents['task'] != case.task or len(contents['sources']) != len(scope['inputs']):
                raise ValueError('The draft review requires the full task and all source files')
            review_packets += 1
        return packet

    def record_body_error(prepared, reply, root):
        try:
            return render(prepared, reply, root)
        except draft_plan.DraftPlanRenderError as error:
            if error.reason == 'body_envelope':
                errors.extend(explain_body_error(prepared, reply))
                normalized = remove_exact_envelope_copy(prepared, reply)
                if normalized is not None:
                    rewrites.append('eligible')
                    if paired is not None and paired.trace:
                        exact_checks.append({'slot': paired.trace[-1]['slot'], 'eligible': True})
                    if arm == 'exact-envelope':
                        rendered = render(prepared, normalized, root)
                        rewrites.append('rendered')
                        if paired is not None:
                            exact_checks[-1].update(score_exact_candidate(sandbox, case, verifier,
                                                                          prepared.draft, rendered))
                        return rendered
            raise

    model = BENCH['LocalDraft']('ollama', BENCH['QWEN'], input_bytes=BENCH['INPUT'],
                                output_tokens=1200, context=8192, timeout=40)
    model.addresses = {raw.decode() for data in case.files.values() for raw in BENCH['MAIL'].findall(data)}
    controller = harness.Harness(sandbox, model, workers, max_calls=BENCH['LOCAL_CALLS'], profile='enterprise',
                                 strategy='vorace', cocoon='full', worker_policy='none', draft_plan=scope)
    system = harness.DRAFT_PLAN_SYSTEM
    if arm == 'fields-first':
        system = system.replace('Use objects with the exact declared names, or arrays of non-empty strings in the listed order.',
                                'Use two objects with the exact editable names and non-empty string values.')
        if system == harness.DRAFT_PLAN_SYSTEM:
            raise ValueError('The draft system format instructions changed')
    with (patch.object(harness, 'prepare_draft_plan', prepare_with_contract),
          patch.object(draft_plan, '_render', record_body_error), patch.object(harness, 'DRAFT_PLAN_SYSTEM', system),
          patch.object(harness, 'draft_review_prompt', check_review),
          patch.object(models, 'http_json', paired) if paired is not None else nullcontext(),
          patch.object(cocoon, 'token_hex', paired.alias_namespace) if paired is not None else nullcontext()):
        row = BENCH['trial'](sandbox, case, arm, repeat, verifier, case.task, scope['draft'], controller, None)
    if row['closed'] and not review_packets:
        raise ValueError('A successful draft must have received a complete review packet')
    row.update(body_headers=errors, exact_envelope_rewrites=rewrites, complete_review_packets=review_packets)
    if paired is not None:
        row.update(response_slots=paired.trace.copy(), exact_candidate_checks=exact_checks,
                   logical_generation_calls=sum(turn.get('calls', 0) for turn in row['frontier_phases']
                                                if turn['phase'] == 'draft_plan'))
    return row


def pair_summary(rows, physical_calls):
    control, exact = rows['current'], rows['exact-envelope']
    common = {call['slot'] for call in control['response_slots']} & {call['slot'] for call in exact['response_slots']}
    eligible = {entry['slot'] for entry in control['exact_candidate_checks']}
    accepted = sorted(entry['slot'] for entry in exact['exact_candidate_checks']
                      if entry.get('passed') and entry['slot'] in common & eligible)
    logical = control['logical_generation_calls'] - exact['logical_generation_calls']
    return {'repeat': control['repeat'], 'physical_inferences': physical_calls, 'matched_response_slots': sorted(common),
            'matched_eligible_public_and_sealed_green': accepted, 'generation_calls_saved': logical,
            'demonstrated_saved_generation': bool(accepted) and logical > 0,
            'logical_total_calls': {arm: row['frontier']['calls'] for arm, row in rows.items()}}


def unmatched_journal(path, hashes):
    if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1 or path.stat().st_size > 64_000:
        raise ValueError('Expected the completed unmatched diagnostic journal')
    rows = [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines()]
    plan = rows[0].get('plan', {}) if rows else {}
    pairs = [row['pair'] for row in rows if 'pair' in row]
    if (not plan.get('paired_responses') or plan.get('paired_alias_namespace') or plan.get('hashes') != hashes
            or not pairs or rows[-1] != {'complete': True}
            or any(pair['matched_response_slots'] for pair in pairs)
            or sum('plan' in row for row in rows) != 1):
        raise ValueError('Expected one completed unmatched diagnostic on the same product and fixtures')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', type=Path)
    parser.add_argument('--preview', action='store_true')
    parser.add_argument('--repeats', type=int, choices=(1, 2), default=2)
    parser.add_argument('--candidate', choices=('plain-body', 'fields-first', 'exact-envelope', 'compare-briefs'),
                        default='plain-body')
    parser.add_argument('--case', choices=('assistance-assurance-fr', 'releve-facture-fr'))
    parser.add_argument('--paired-responses', action='store_true')
    parser.add_argument('--continue-unmatched', action='store_true',
                        help='Append after an initial diagnostic with zero matching wire payloads')
    args = parser.parse_args()
    if args.preview == (args.out is not None):
        parser.error('Choose either --preview or a new journal via --out')
    if args.paired_responses and (args.candidate != 'exact-envelope' or args.case != 'assistance-assurance-fr'):
        parser.error('--paired-responses requires --candidate exact-envelope --case assistance-assurance-fr')
    if args.continue_unmatched and (args.preview or not args.paired_responses):
        parser.error('--continue-unmatched requires an existing --out and --paired-responses')
    if args.out is not None and not args.continue_unmatched and (args.out.exists() or args.out.is_symlink()):
        parser.error('The journal must be a new path')
    cases, inputs, hashes = BENCH['load_inputs'](public_feedback=True)
    if args.continue_unmatched:
        unmatched_journal(args.out, hashes)
    if args.case is not None:
        cases = tuple(case for case in cases if case.slug == args.case)
    sandbox = BENCH['Sandbox']()
    sandbox.check()
    sizes = BENCH['preflight'](sandbox, cases, inputs, paid=False)
    arms = ('current', 'field-brief', 'policy-brief') if args.candidate == 'compare-briefs' else ('current', args.candidate)
    schedule = BENCH['schedule'](cases, args.repeats, arms)
    plan = {'schedule': schedule, 'hashes': hashes, 'model': BENCH['QWEN'], 'max_calls': BENCH['LOCAL_CALLS'],
            'usd_cap': '0', 'instruction': {'plain-body': INSTRUCTION, 'fields-first': FIELDS_FIRST}.get(args.candidate),
            'probe_sha256': sha256(Path(__file__).read_bytes()).hexdigest()}
    if args.candidate == 'compare-briefs':
        plan['brief_basis'] = {'field-brief': 'public task rephrased as editable fields',
                              'policy-brief': 'editable fields with steps restated from public source rules'}
        for case in cases:
            scopes, _, _ = inputs[case.slug]
            with TemporaryDirectory(prefix='gamma-field-brief-preview-') as name:
                root, _ = BENCH['setup'](case, Path(name))
                prepared = draft_plan.prepare_draft_plan(BENCH['Workspace'](root), scopes['projection'], case.task)
                for arm in arms[1:]:
                    brief = generation_brief(prepared, case, arm)
                    size = len((harness.DRAFT_PLAN_SYSTEM + cocoon.CocoonRedactor().mask_text(brief.prompt)).encode())
                    if size > BENCH['INPUT']:
                        raise ValueError('The generation brief exceeds the masked input limit')
                    sizes[case.slug][arm] = {'generation_bytes_after_masking': size,
                                             'editable_body_sections': list(brief.draft_sections)}
    if args.paired_responses:
        plan['paired_responses'] = True
        plan['paired_alias_namespace'] = True
        plan['max_physical_calls_per_pair'] = 2 * BENCH['LOCAL_CALLS']
    if args.preview:
        print(json.dumps({'plan': plan, 'dossiers': sizes}, ensure_ascii=False))
        return
    BENCH['check_ollama_model'](BENCH['QWEN'])
    workers = BENCH['Workers'](sandbox, BENCH['UPSTREAM'] / 'spider-harness',
                               BENCH['UPSTREAM'] / 'spider-harness-tarantula-v2',
                               model=BENCH['QWEN'], steps=7, timeout=120, context=8192)
    workers.check('spider')
    by_case = {case.slug: case for case in cases}
    with args.out.open('a' if args.continue_unmatched else 'x', encoding='utf-8') as journal:
        def append(value):
            print(json.dumps(value, ensure_ascii=False), file=journal, flush=True)

        append({'plan': plan})
        for passage in schedule:
            slug = passage['case']
            paired = PairResponses(models.http_json) if args.paired_responses else None
            rows = {}
            for arm in passage['arms']:
                if BENCH['load_inputs'](public_feedback=True)[2] != hashes:
                    raise RuntimeError('The product or fixtures changed during the probe')
                if paired is not None:
                    paired.start_arm()
                row = trial(sandbox, by_case[slug], inputs[slug], workers, arm, passage['repeat'], paired=paired)
                rows[arm] = row
                append(row)
            if paired is not None:
                append({'pair': pair_summary(rows, paired.physical_calls)})
        append({'complete': True})


if __name__ == '__main__':
    main()
