from copy import deepcopy
from preferences import build


def rejects(expected, *layers):
    try:
        build(*layers)
    except ValueError as exc:
        assert str(exc) == expected, 'rejection_code'
    else:
        assert False, 'missing_rejection'


defaults = {'captions': True, 'zoom': 100, 'contrast': False}
device = {'captions': False, 'zoom': 155, 'contrast': True}
session = {'zoom': None, 'contrast': False}
original = deepcopy((defaults, device, session))
assert list(build(defaults, device, session).items()) == [('contrast', False), ('zoom', 100), ('captions', False)], 'overlay_reset'
assert (defaults, device, session) == original, 'preserve_inputs'
assert build(defaults, {}, {'zoom': 75})['zoom'] == 75
assert build(defaults, {'zoom': 200}, {})['zoom'] == 200
rejects('bad_option', defaults, {'zoom': 197}, {'zoom': 150})
rejects('bad_option', defaults, {'captions': 0}, {'captions': True})
rejects('bad_option', {**defaults, 'zoom': None}, {}, {})
rejects('unknown_option', defaults, {'brightness': None}, {})
rejects('missing_defaults', {'zoom': 100, 'contrast': True}, {}, {})
