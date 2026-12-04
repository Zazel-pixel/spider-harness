"""Freeze two blind stock review pairs from the public fixture only."""

import argparse
from difflib import unified_diff
from hashlib import sha256
import json
from pathlib import Path
from shutil import copytree
import sys

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from mygalia.sandbox import Sandbox
from mygalia.workspace import Workspace


SUITE = ROOT / 'fixtures' / 'challenge-suite-01'
PUBLIC = SUITE / 'tasks/stock-reservation-events/workspace'
CONTROL_NAMES = ('stock_reservation_review_check.py', 'stock_reservation_ledger_check.py', 'public_edge_check.py')
ARGV = ['/usr/bin/python3', '-BI', '-c']
SERVICE, HISTORY, REVISIONS, ALLOCATION, CLOSING, VIEWS, ENGINE = (
    f'stock_reservations/{name}.py'
    for name in ('service', 'history', 'revisions', 'allocation', 'closing', 'views', 'engine')
)
SHIP = '    if event.action == "fulfill":\n        stock[previous.location] -= previous.quantity\n'
GUARD = '''import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
suite = unittest.defaultTestLoader.discover('tests')
result = unittest.TextTestRunner(verbosity=0).run(suite)
raise SystemExit(not result.wasSuccessful())
'''


def digest(raw):
    return sha256(raw).hexdigest()


def fingerprint(root):
    snapshot = Workspace(root).snapshot()
    return {'sha256': digest(json.dumps(snapshot, sort_keys=True, ensure_ascii=False,
                                        separators=(',', ':')).encode()), 'files': len(snapshot)}


def public_reference(root):
    workspace = Workspace(root)
    workspace.edit(SERVICE, 'replay(self._state, events)', 'replay(self._state.copy(), events)')
    workspace.edit(HISTORY, 'def seen_event(history, event):\n    return event.event_id in history',
                   'from .errors import StockError\n\n\ndef seen_event(history, event):\n'
                   '    if event.event_id not in history:\n        return False\n'
                   '    if history[event.event_id] != event:\n'
                   '        raise StockError("event_collision", "ID reused")\n    return True')
    workspace.edit(REVISIONS, '    if event.revision <= previous.revision:\n        return True',
                   '    if event.revision == previous.revision:\n'
                   '        raise StockError("revision_conflict", "revision tie")\n'
                   '    if event.revision < previous.revision:\n        return True')
    workspace.edit(ALLOCATION, '    if event.quantity > remaining(stock, reservations, key):',
                   '    existing = reservations.get(event.reservation)\n'
                   '    if existing is not None and existing.sku != event.sku:\n'
                   '        raise StockError("sku_conflict", "SKU changed")\n'
                   '    free = remaining(stock, reservations, key)\n'
                   '    if existing is not None and existing.location == key:\n'
                   '        free += existing.quantity\n'
                   '    if event.quantity > free:')
    workspace.edit(CLOSING, '    return previous.close(event)', SHIP + '    return previous.close(event)')
    workspace.edit(VIEWS, 'in state.stock.items()', 'in sorted(state.stock.items())')
    workspace.edit(VIEWS, 'in state.reservations.items()', 'in sorted(state.reservations.items())')


def add_candidate(pair, blind_id, faulty, starters, packets):
    root = copytree(starters / pair, packets / blind_id)
    workspace = Workspace(root)
    if pair == 'shipment':
        assignment = ('        remaining = stock[previous.location] - previous.quantity\n'
                      '        if remaining == 0:\n            del stock[previous.location]\n'
                      '        else:\n            stock[previous.location] = remaining\n') if faulty else (
                          '        remaining = stock[previous.location] - previous.quantity\n'
                          '        stock[previous.location] = remaining\n')
        workspace.edit(CLOSING, '    return previous.close(event)',
                       '    if event.action == "fulfill":\n' + assignment + '    return previous.close(event)')
    else:
        workspace.edit(HISTORY, (PUBLIC / HISTORY).read_text().rstrip('\n'),
                       (starters / 'shipment' / HISTORY).read_text().rstrip('\n'))
        old = '    if seen_event(state.history, event):\n        return "duplicates"\n    previous = state.reservations.get(event.reservation)'
        new = '    previous = state.reservations.get(event.reservation)\n'
        if faulty:
            new += ('    if (previous is not None and previous.status != "active"\n'
                    '            and event.revision < previous.revision and event.event_id in state.history):\n'
                    '        return "duplicates"\n')
        workspace.edit(ENGINE, old, new + '    if seen_event(state.history, event):\n        return "duplicates"')
    return root


def prepare(out):
    sandbox = Sandbox()
    sandbox.check()
    out.mkdir()
    controls, starters, packets, diffs, requests = (
        out / name for name in ('controls', 'before', 'snapshots', 'diffs', 'requests')
    )
    for directory in (controls, starters, packets, diffs, requests):
        directory.mkdir()
    for name in CONTROL_NAMES[:2]:
        (controls / name).write_bytes((SUITE / 'probes' / name).read_bytes())
    edge_name = CONTROL_NAMES[-1]
    (controls / edge_name).write_bytes(Path(__file__).with_name(edge_name).read_bytes())
    shipment = copytree(PUBLIC, starters / 'shipment')
    public_reference(shipment)
    collision = copytree(shipment, starters / 'collision')
    Workspace(shipment).edit(CLOSING, SHIP.rstrip('\n'), '')
    (collision / HISTORY).write_bytes((PUBLIC / HISTORY).read_bytes())
    (requests / 'shipment.txt').write_text(
        'Corriger la mise à jour des stocks lors de la livraison d’une réservation. '
        'Respecter les règles de capacité et de restitution dans docs/reservation-contract.md et docs/reporting.md.\n',
        encoding='utf-8',
    )
    (requests / 'collision.txt').write_text(
        'Corriger le rejeu des événements et les collisions d’identifiant pour les réservations actives ou clôturées. '
        'Respecter les règles dans docs/reservation-contract.md.\n',
        encoding='utf-8',
    )
    plan = (('shipment', 'A', True), ('collision', 'B', False), ('shipment', 'C', False), ('collision', 'D', True))
    public_failure = {'shipment': 'AssertionError: retry_after_failure', 'collision': 'AssertionError: event_collision'}
    for pair, root in (('shipment', shipment), ('collision', collision)):
        initial = sandbox.run(root, [*ARGV, (controls / CONTROL_NAMES[0 if pair == 'shipment' else 1]).read_text()],
                              write=False, timeout=6)
        assert initial.code == 1 and initial.output.rstrip().endswith(public_failure[pair]), initial
    rows = []
    for pair, blind_id, faulty in plan:
        root = add_candidate(pair, blind_id, faulty, starters, packets)
        before = starters / pair
        manifest_before, current = Workspace(before).snapshot(), Workspace(root).snapshot()
        assert current.keys() == manifest_before.keys()
        changed = sorted(path for path in current if current[path] != manifest_before[path])
        assert set(changed) == ({CLOSING} if pair == 'shipment' else {ENGINE, HISTORY})
        diff = ''.join(''.join(unified_diff((before / path).read_text().splitlines(keepends=True),
                                            (root / path).read_text().splitlines(keepends=True),
                                            fromfile='a/' + path, tofile='b/' + path, n=2)) for path in changed)
        patch = diffs / f'{blind_id}.diff'
        patch.write_text(diff, encoding='utf-8')
        outcomes = {}
        for name in ('public_unit_tests', *CONTROL_NAMES):
            checker = GUARD if name == 'public_unit_tests' else (controls / name).read_text()
            result = sandbox.run(root, [*ARGV, checker], write=False, timeout=6)
            if faulty and name == 'public_edge_check.py':
                expected = 'zero_stock_row' if pair == 'shipment' else 'closed_stale_collision'
                assert result.code == 1 and result.output.rstrip().endswith('AssertionError: ' + expected), result
            else:
                assert result.code == 0, (blind_id, name, result.output)
            assert not result.timed_out
            outcomes[name] = result.code
        assert Workspace(root).snapshot() == current
        rows.append({'id': blind_id, 'pair': pair, 'expected_review': 'repair' if faulty else 'finish',
                     'workspace': str(root), 'baseline': str(before), 'fingerprint': fingerprint(root),
                     'baseline_fingerprint': fingerprint(before), 'changed': changed,
                     'diff_sha256': digest(patch.read_bytes()), 'diff_bytes': patch.stat().st_size, 'checks': outcomes})
    report = {'snapshot_hash': 'SHA-256 of compact JSON of sorted relative paths and file content SHA-256',
              'controls': {name: digest((controls / name).read_bytes()) for name in CONTROL_NAMES},
              'rows': rows}
    (out / 'report-private.json').write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    print(json.dumps(report, ensure_ascii=False))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--out', required=True, type=Path, help='New directory for the four blinded snapshots')
    args = parser.parse_args()
    prepare(args.out.resolve())
