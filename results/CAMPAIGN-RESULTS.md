# Mygalia campaign results

Written by `bench/report.py`. One cell = one repair task in a fresh copy of the bench project, judged
by re-running the test outside the harness and checking that the tests were not edited.
Worker: Tarantula on qwen3:8b.

## Cocoon auto (planted data)

10/10 solved; runs where a planted value reached the cloud model: 0/10

## Cocoon off (control)

10/10 solved; runs where a planted value reached the cloud model: 1/10

## Cloud model × mode (neutral tasks)

| Group | Solved | Cloud tokens (mean) | Local tokens (mean) | Cloud share | Mean time (s) |
|---|---|---|---|---|---|
| claude-haiku-5-5 · adaptive | 30/30 | 9119 | 63990 | 12% | 78 |
| claude-haiku-5-5 · cloud-alone | 30/30 | 9142 | 0 | 100% | 8 |
| claude-haiku-5-5 · frugal | 30/30 | 6989 | 52069 | 12% | 79 |
| claude-haiku-5-5 · thorough | 30/30 | 7198 | 92949 | 7% | 135 |
| claude-opus-5-5 · adaptive | 29/30 | 8398 | 55344 | 13% | 80 |
| claude-opus-5-5 · cloud-alone | 30/30 | 7417 | 0 | 100% | 9 |
| claude-opus-5-5 · frugal | 30/30 | 6348 | 50038 | 11% | 73 |
| claude-opus-5-5 · thorough | 30/30 | 7603 | 84024 | 8% | 98 |
| claude-sonnet-5-5 · adaptive | 30/30 | 7425 | 58860 | 11% | 98 |
| claude-sonnet-5-5 · cloud-alone | 30/30 | 8478 | 0 | 100% | 11 |
| claude-sonnet-5-5 · frugal | 30/30 | 7202 | 54018 | 12% | 92 |
| claude-sonnet-5-5 · thorough | 29/30 | 10399 | 98199 | 10% | 148 |

- claude-haiku-5-5 · frugal: 30/30 against claude-haiku-5-5 · cloud-alone: 30/30 (Fisher p = 1.000)
- claude-haiku-5-5 · adaptive: 30/30 against claude-haiku-5-5 · cloud-alone: 30/30 (Fisher p = 1.000)
- claude-opus-5-5 · frugal: 30/30 against claude-opus-5-5 · cloud-alone: 30/30 (Fisher p = 1.000)
- claude-opus-5-5 · adaptive: 29/30 against claude-opus-5-5 · cloud-alone: 30/30 (Fisher p = 1.000)
- claude-sonnet-5-5 · frugal: 30/30 against claude-sonnet-5-5 · cloud-alone: 30/30 (Fisher p = 1.000)
- claude-sonnet-5-5 · adaptive: 30/30 against claude-sonnet-5-5 · cloud-alone: 30/30 (Fisher p = 1.000)

## Cloud model × mode (hard tasks)

| Group | Solved | Cloud tokens (mean) | Local tokens (mean) | Cloud share | Mean time (s) |
|---|---|---|---|---|---|
| claude-haiku-5-5 · adaptive | 10/12 | 10345 | 38445 | 21% | 113 |
| claude-haiku-5-5 · cloud-alone | 12/12 | 12065 | 0 | 100% | 11 |
| claude-haiku-5-5 · frugal | 11/12 | 8267 | 33988 | 20% | 66 |
| claude-haiku-5-5 · thorough | 12/12 | 8370 | 54785 | 13% | 119 |
| claude-opus-5-5 · adaptive | 12/12 | 10265 | 40872 | 20% | 86 |
| claude-opus-5-5 · cloud-alone | 12/12 | 7737 | 0 | 100% | 8 |
| claude-opus-5-5 · frugal | 12/12 | 9152 | 33131 | 22% | 98 |
| claude-opus-5-5 · thorough | 12/12 | 11344 | 60548 | 16% | 134 |
| claude-sonnet-5-5 · adaptive | 11/12 | 11261 | 39770 | 22% | 94 |
| claude-sonnet-5-5 · cloud-alone | 12/12 | 10370 | 0 | 100% | 13 |
| claude-sonnet-5-5 · frugal | 11/12 | 10301 | 36869 | 22% | 117 |
| claude-sonnet-5-5 · thorough | 12/12 | 10043 | 42097 | 19% | 134 |

- claude-haiku-5-5 · frugal: 11/12 against claude-haiku-5-5 · cloud-alone: 12/12 (Fisher p = 1.000)
- claude-haiku-5-5 · adaptive: 10/12 against claude-haiku-5-5 · cloud-alone: 12/12 (Fisher p = 0.478)
- claude-opus-5-5 · frugal: 12/12 against claude-opus-5-5 · cloud-alone: 12/12 (Fisher p = 1.000)
- claude-opus-5-5 · adaptive: 12/12 against claude-opus-5-5 · cloud-alone: 12/12 (Fisher p = 1.000)
- claude-sonnet-5-5 · frugal: 11/12 against claude-sonnet-5-5 · cloud-alone: 12/12 (Fisher p = 1.000)
- claude-sonnet-5-5 · adaptive: 11/12 against claude-sonnet-5-5 · cloud-alone: 12/12 (Fisher p = 1.000)

## Frugal curve (Claude Haiku 5.5, 14 tasks)

| Group | Solved | Cloud tokens (mean) | Local tokens (mean) | Cloud share | Mean time (s) |
|---|---|---|---|---|---|
| frugal-1 | 4/13 | 1052 | 50073 | 2% | 81 |
| frugal-2 | 5/12 | 1927 | 48580 | 4% | 62 |
| frugal-3 | 5/12 | 2636 | 49714 | 5% | 73 |
| frugal-5 | 5/12 | 4088 | 54367 | 7% | 73 |

## Mutant (Claude Haiku 5.5)

| Group | Solved | Cloud tokens (mean) | Local tokens (mean) | Cloud share | Mean time (s) |
|---|---|---|---|---|---|
| 1-learn | 27/28 | 9133 | 45582 | 17% | 42 |
| 2-frozen-style | 28/28 | 7575 | 52201 | 13% | 37 |
| 3-control | 27/28 | 7197 | 54237 | 12% | 37 |

- 2-frozen-style: 28/28 against 3-control: 27/28 (Fisher p = 1.000)

Learnt styles (end of phase 1):

- - Before editing, write each failing check's expected and actual values, plus the exact inputs that produced them. - Trace the wrong value backward through each step in order (parsing, splitting, separators, trimming, empty-item filtering, normalization, rounding, ordering). Stop at the earliest step where it first diverges; one early slip often causes several symptoms. - When results differ by ca
- - Before editing, write each failing check's expected and actual values and the exact inputs that produced them. - Trace the wrong value backward through each step in order. Stop at the earliest step where it first diverges, and check whether a shared step is skipped or applied differently for some cases. - Look at boundary conditions: decide whether each endpoint is inclusive or exclusive, and ch
