# Site capacity

The site catalog expresses available simultaneous crew units. Two jobs at different sites do not compete. At one timestamp, capacity released by a finishing job is available to a job starting at that same timestamp.

A plan whose peak exceeds capacity is invalid as a whole. Never silently omit a conflicting booking to make a plan publishable. The change report carries the maximum concurrent crew consumption at each configured site.
