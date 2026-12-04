# Assembly kit expansion

Call `kit.expand_kit(name, catalogue)`. Catalogue is a dictionary from kit names to lists of `(component, quantity)` tuples. A component with no catalogue entry is a leaf. Unknown root kits raise `ValueError('unknown_kit')`.

Return leaf quantities as a list of `(leaf, total)` tuples in depth-first order of first appearance. Multiply quantities along each path and add all occurrences. Quantities must be positive plain Python integers, so booleans are invalid and raise `ValueError('bad_count')`. Reject cycles on the current ancestry with `ValueError('kit_cycle')`, while shared sub-kits in different branches remain valid. Ignore unused catalogue entries. Preserve the catalogue. Standard library only.
