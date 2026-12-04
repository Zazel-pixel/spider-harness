from preferences import build

starter = {'contrast': False, 'zoom': 100, 'captions': True}
assert build(starter, {}, {'captions': False}) == {**starter, 'captions': False}, 'explicit_false'
assert build(starter, {'zoom': 125}, {'zoom': None}) == starter, 'default_reset'
try:
    build(starter, {'zoom': 88}, {'zoom': 120})
except ValueError as exc:
    assert str(exc) == 'bad_option', 'hidden_invalid_value'
else:
    assert False, 'hidden_invalid_value'
