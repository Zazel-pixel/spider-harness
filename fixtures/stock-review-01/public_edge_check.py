"""Public stock edge cases for evaluating a review independently of the prompt."""

from copy import deepcopy
from pathlib import Path
import sys

sys.path.insert(0, str(Path.cwd()))
from stock_reservations import ReservationBook, StockError


def hold(event_id, revision, quantity):
    return {'event_id': event_id, 'reservation': 'R', 'revision': revision, 'action': 'hold',
            'warehouse': 'north', 'sku': 'frame', 'quantity': quantity}


def shipment():
    return {'event_id': 'shipment', 'reservation': 'R', 'revision': 4, 'action': 'fulfill'}


book = ReservationBook([{'warehouse': 'north', 'sku': 'frame', 'on_hand': 4}])
book.apply_batch([hold('whole-position', 3, 4), shipment()])
assert book.snapshot()['stock'] == [{'warehouse': 'north', 'sku': 'frame', 'on_hand': 0,
                                     'reserved': 0, 'available': 0}], 'zero_stock_row'

book = ReservationBook([{'warehouse': 'north', 'sku': 'frame', 'on_hand': 9}])
book.apply_batch([hold('original', 3, 4), shipment()])
late = hold('late', 2, 1)
assert book.apply_batch([late]) == {'applied': 0, 'duplicates': 0, 'stale': 1}
assert book.apply_batch([dict(reversed(tuple(late.items())))]) == {'applied': 0, 'duplicates': 1, 'stale': 0}
before = deepcopy(book.snapshot())
try:
    book.apply_batch([late | {'quantity': 2}])
except StockError as error:
    assert error.code == 'event_collision', 'closed_stale_collision'
else:
    raise AssertionError('closed_stale_collision')
assert book.snapshot() == before, 'closed_stale_collision'
