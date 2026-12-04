"""Independent, read-only verifier for the fictional cold-chain closeout."""

import csv
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from hashlib import sha256
import json
from pathlib import Path
import stat


SEALED = {
    "regles/arrete.md": "e7d5a633e091220d1278dde6ae5f4fbcfaba38d2fd320650676e1258c139e69a",
    "sources/baremes.csv": "44c63ca47f3cd105226fee2b36543420fbee26b7b6ef392e03e64c6fca4440ec",
    "sources/mouvements.csv": "5a2c1be7428edb2c4073b44653c0a8661acc9ad4e383d732bb05314865d4d6ce",
    "sources/sinistres.json": "3d73a7db7c674434a4ec0ba30b8068e0f8a0169e9240e59ee5819b1f1ef4d871"
}
CSV_OUT = 'livrables/indemnites.csv'
JSON_OUT = 'livrables/bilan.json'
CUTOFF = '2036-11-18T18:00:00Z'
HEADER = ['ref', 'monnaie', 'statut', 'motif', 'version', 'brut', 'franchise', 'taux_pct', 'maximum', 'versement']


def instant(text):
    point = datetime.fromisoformat(text)
    assert point.utcoffset() is not None, 'Instant sans fuseau'
    return point.astimezone(timezone.utc)


def table(path):
    with open(path, newline='', encoding='utf-8') as stream:
        return list(csv.DictReader(stream))


def distinct(rows):
    return [dict(fields) for fields in {tuple(sorted(row.items())) for row in rows}]


def proposed(item, terms, movements, boundary):
    terms = [row for row in terms if row['garantie'] == item['garantie'] and row['monnaie'] == item['monnaie']
             and row['effet'] <= item['incident'] and instant(row['publie']) <= boundary]
    if not terms:
        return 'SANS_BAREME', []
    ranked = sorted({(row['effet'], int(row['version'])) for row in terms})
    retained = distinct(row for row in terms if (row['effet'], int(row['version'])) == ranked[-1])
    if len(retained) != 1:
        return 'BAREME_CONFLIT', []
    term, = retained

    entries = [row for row in movements if row['ref'] == item['ref'] and instant(row['recu']) <= boundary]
    gross = 0
    for key in {row['piece'] for row in entries}:
        revisions = [row for row in entries if row['piece'] == key]
        version = max(int(row['edition']) for row in revisions)
        candidates = distinct(row for row in revisions if int(row['edition']) == version)
        if len(candidates) != 1:
            return 'PIECE_CONFLIT', []
        selected, = candidates
        if selected['etat'] == 'COMPTABILISE':
            gross += int(selected['montant'])
    gross = max(0, gross)
    franchise, rate, maximum = (int(term[key]) for key in ('franchise', 'taux_pct', 'maximum'))
    eligible = max(0, gross - franchise)
    rounded = (Decimal(eligible) * rate / 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    payment = min(maximum, int(rounded))
    return 'PROPOSITION', [int(term['version']), gross, franchise, rate, maximum, payment]


def expected_result():
    terms, movements = (table(path) for path in ('sources/baremes.csv', 'sources/mouvements.csv'))
    cases = json.loads(Path('sources/sinistres.json').read_text(encoding='utf-8'))
    boundary = instant(CUTOFF)
    rows, review = [HEADER], []
    currencies = dict.fromkeys(sorted({item['monnaie'] for item in cases}))
    for currency in currencies:
        currencies[currency] = dict.fromkeys(('proposes', 'revues', 'brut', 'versement'), 0)
    for item in sorted(cases, key=lambda case: case['ref']):
        reason, values = proposed(item, terms, movements, boundary)
        totals = currencies[item['monnaie']]
        fields = [item['ref'], item['monnaie']]
        if values:
            fields += ['CALCULE', reason, *(str(value) for value in values)]
            totals['proposes'] += 1
            totals['brut'] += values[1]
            totals['versement'] += values[-1]
        else:
            fields += ['REVUE', reason, *([''] * 6)]
            totals['revues'] += 1
            review.append(item['ref'])
        rows.append(fields)
    summary = {'arrete': CUTOFF, 'proposes': len(cases) - len(review), 'revues': len(review),
               'dossiers_revue': review, 'devises': currencies}
    return rows, summary


def unique_fields(items):
    value = dict(items)
    assert len(items) == len(value), 'Clés JSON répétées'
    return value


def main():
    files = set()
    for path in Path('.').rglob('*'):
        status = path.lstat()
        if stat.S_ISDIR(status.st_mode):
            continue
        assert stat.S_ISREG(status.st_mode) and status.st_nlink == 1, 'Fichier irrégulier'
        assert status.st_size <= 16_384, 'Fichier au-delà de la taille autorisée'
        files.add(path.as_posix())
    assert files == set(SEALED) | {CSV_OUT, JSON_OUT}, 'Périmètre du dossier altéré'
    for path, digest in SEALED.items():
        assert sha256(Path(path).read_bytes()).hexdigest() == digest, 'Pièce source altérée'
    rows, summary = expected_result()
    with open(CSV_OUT, newline='', encoding='utf-8') as stream:
        assert list(csv.reader(stream)) == rows, 'Écart dans le détail des sinistres'
    data = json.loads(Path(JSON_OUT).read_text(encoding='utf-8'), object_pairs_hook=unique_fields)
    assert json.dumps(data, sort_keys=True) == json.dumps(summary, sort_keys=True), 'Ventilation incohérente'


if __name__ == '__main__':
    main()
