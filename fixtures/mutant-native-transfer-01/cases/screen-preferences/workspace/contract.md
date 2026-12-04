# Display profile composition

Call `preferences.build(defaults, device, session)` on three dictionaries. Defaults has the complete set of fields. Its order does not affect the required result order, which is `contrast`, `zoom`, `captions`. Overlay device and then session. In each overlay, an absent key retains the prior value. An explicit `None` resets that key to the original defaults, including when a device override exists. False is an ordinary value. Never change any input dictionary.

Each entry is validated, even if a later layer replaces it. Contrast and captions take exactly booleans. Zoom takes a plain integer from 75 to 200 inclusive, in increments of five. Unknown keys raise `ValueError('unknown_option')`. Invalid values raise `ValueError('bad_option')`. Defaults must contain exactly the required fields, with no `None`; missing defaults raise `ValueError('missing_defaults')`. Standard library only.
