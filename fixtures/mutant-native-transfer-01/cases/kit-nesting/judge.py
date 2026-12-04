from copy import deepcopy
from kit import expand_kit


def rejects(expected, root, catalogue):
    try:
        expand_kit(root, catalogue)
    except ValueError as exc:
        assert str(exc) == expected, 'rejection_code'
    else:
        assert False, 'missing_rejection'


nodes = {'board': [('mount', 2), ('cap', 1), ('spare', 3)], 'mount': [('spare', 2), ('stud', 3)],
         'cap': [('mount', 1), ('rim', 2)], 'unrelated': [('unrelated', True)]}
before = deepcopy(nodes)
assert expand_kit('board', nodes) == [('spare', 9), ('stud', 9), ('rim', 2)], 'order_and_shared_subtree'
assert nodes == before, 'preserve_catalogue'
assert expand_kit('empty', {'empty': []}) == [], 'empty_kit'
for count in (True, False, -1, 0, '2'):
    rejects('bad_count', 'a', {'a': [('b', 1)], 'b': [('leaf', count)]})
rejects('kit_cycle', 'z', {'z': [('y', 2)], 'y': [('z', 1)]})
rejects('unknown_kit', 'none', {})
