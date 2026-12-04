### Réussites et jetons par tâche

Chaque case : réussites / passages · médiane des jetons du passage (prompt et sortie, indexation comprise).

| Tâche | Baseline | `pi` | Spider R7 | Spider R8 |
|---|---|---|---|---|
| 1 | 0/5 · 18 473 | 0/5 · 6 476 | 5/5 · 13 597 | 5/5 · 13 719 |
| 2 | 5/5 · 15 448 | 5/5 · 11 137 | 5/5 · 44 181 | 5/5 · 44 959 |
| 3 | 0/5 · 39 265 | 1/5 · 10 947 | 5/5 · 10 424 | 5/5 · 10 504 |
| 4 | 0/5 · 57 132 | 2/5 · 25 210 | 5/5 · 23 791 | 5/5 · 24 570 |
| 5 | 0/5 · 85 664 | 1/5 · 10 760 | 0/5 · 49 688 | 2/5 · 65 460 |
| 6 (hors échantillon) | 0/5 · 52 672 | 2/5 · 10 261 | 1/5 · 46 639 | 0/5 · 57 466 |
| 7 (hors échantillon) | 0/5 · 4 078 | 0/5 · 4 653 | 1/5 · 38 156 | 0/5 · 38 624 |
| 8 (hors échantillon) | 5/5 · 4 226 | 5/5 · 2 913 | 5/5 · 11 355 | 5/5 · 11 445 |
| **1 à 5** | **5/25** | **9/25** | **20/25** | **22/25** |
| **1 à 5 sans la 2** | **0/20** | **4/20** | **15/20** | **17/20** |
| **6 à 8** | **5/15** | **7/15** | **7/15** | **5/15** |
| **Toutes** | **10/40** | **16/40** | **27/40** | **27/40** |

### Par bras, toutes tâches confondues

| Bras | Réussites | Jetons par passage (médiane) | dont indexation (médiane) | Appels (médiane) | Durée (médiane) |
|---|---|---|---|---|---|
| Baseline | 10/40 | 18 724 | 0 | 5 | 9 s |
| `pi` | 16/40 | 7 898 | 0 | 5 | 6 s |
| Spider R7 | 27/40 | 33 366 | 5 740 | 7 | 37 s |
| Spider R8 | 27/40 | 35 666 | 5 749 | 8 | 38 s |
