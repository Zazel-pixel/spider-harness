from kit import expand_kit

starter = {'a': [('b', 2)], 'b': [('bolt', 3)]}
assert expand_kit('a', starter) == [('bolt', 6)], 'nested_quantity'
assert starter == {'a': [('b', 2)], 'b': [('bolt', 3)]}, 'source_unchanged'
branch = {'a': [('b', 1), ('seal', 1), ('b', 1)], 'b': [('pin', 1)]}
assert expand_kit('a', branch) == [('pin', 2), ('seal', 1)], 'shared_component'
try:
    expand_kit('a', {'a': [('leaf', True)]})
except ValueError as exc:
    assert str(exc) == 'bad_count', 'count_type'
else:
    assert False, 'count_type'
