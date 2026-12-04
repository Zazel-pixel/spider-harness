### Réussites et jetons par tâche

Chaque case : réussites / passages · médiane des jetons du passage (prompt et sortie, indexation comprise).

| Tâche | Baseline | `pi` | Spider R8 | Spider R8, index sans IA | Tarantula 2.1 |
|---|---|---|---|---|---|
| 1 | 0/5 · 18 552 | 0/5 · 4 799 | 5/5 · 13 721 | 5/5 · 5 404 | 5/5 · 5 922 |
| 2 | 5/5 · 15 499 | 5/5 · 11 144 | 5/5 · 49 710 | 4/5 · 56 622 | 5/5 · 17 742 |
| 3 | 0/5 · 39 265 | 0/5 · 15 867 | 5/5 · 10 556 | 5/5 · 5 237 | 5/5 · 5 321 |
| 4 | 0/5 · 57 194 | 2/5 · 20 688 | 5/5 · 24 703 | 5/5 · 19 651 | 5/5 · 17 262 |
| 5 | 0/5 · 73 620 | 1/5 · 7 207 | 1/5 · 63 420 | 1/5 · 58 341 | 4/5 · 18 478 |
| 6 (hors échantillon) | 0/5 · 52 726 | 1/5 · 11 284 | 1/5 · 57 872 | 0/5 · 43 875 | 5/5 · 10 540 |
| 7 (hors échantillon) | 0/5 · 3 940 | 0/5 · 6 366 | 1/5 · 37 355 | 0/5 · 34 637 | 4/5 · 5 801 |
| 8 (hors échantillon) | 5/5 · 4 185 | 5/5 · 2 887 | 5/5 · 11 459 | 5/5 · 5 435 | 5/5 · 5 504 |
| 9 (neutre) | 0/5 · 8 444 | 1/5 · 6 785 | 3/5 · 37 818 | 3/5 · 19 688 | 5/5 · 25 766 |
| 10 (neutre) | 0/5 · 8 987 | 1/5 · 4 709 | 1/5 · 47 421 | 0/5 · 22 577 | 0/5 · 44 223 |
| 11 (neutre) | 0/5 · 4 262 | 1/5 · 9 220 | 3/5 · 51 890 | 5/5 · 50 781 | 5/5 · 15 510 |
| 12 (neutre) | 0/5 · 17 335 | 1/5 · 2 881 | 3/5 · 25 159 | 4/5 · 29 741 | 5/5 · 18 715 |
| **1 à 5** | **5/25** | **8/25** | **21/25** | **20/25** | **24/25** |
| **1 à 5 sans la 2** | **0/20** | **3/20** | **16/20** | **16/20** | **19/20** |
| **6 à 8** | **5/15** | **6/15** | **7/15** | **5/15** | **14/15** |
| **9 à 12 (neutres)** | **0/20** | **4/20** | **10/20** | **12/20** | **15/20** |
| **Toutes** | **10/60** | **18/60** | **38/60** | **37/60** | **53/60** |

### Par bras, toutes tâches confondues

| Bras | Réussites | Jetons par passage (médiane) | dont indexation (médiane) | Appels (médiane) | Durée (médiane) |
|---|---|---|---|---|---|
| Baseline | 10/60 | 17 127 | 0 | 4 | 8 s |
| `pi` | 18/60 | 6 813 | 0 | 4 | 6 s |
| Spider R8 | 38/60 | 37 586 | 6 285 | 8 | 33 s |
| Spider R8, index sans IA | 37/60 | 23 232 | 0 | 7 | 14 s |
| Tarantula 2.1 | 53/60 | 15 510 | 0 | 4 | 8 s |

### Ce que coûte une tâche réussie

Total des jetons et du temps de tous les passages du bras (échecs compris), divisé par ses réussites.

**Toutes les tâches**

| Bras | Réussites | Jetons par tâche réussie | Temps par tâche réussie | Durée d'un passage (médiane) | dont avant le tour (médiane) |
|---|---|---|---|---|---|
| Baseline | 10/60 | 159 264 | 70 s | 8,0 s | 0,2 s |
| `pi` | 18/60 | 33 799 | 26 s | 6,0 s | 0,4 s |
| Spider R8 | 38/60 | 55 359 | 51 s | 33,2 s | 19,0 s |
| Spider R8, index sans IA | 37/60 | 45 569 | 27 s | 13,6 s | 0,2 s |
| Tarantula 2.1 | 53/60 | 18 845 | 10 s | 7,6 s | 0,2 s |

**Tâches neutres (9 à 12)**

| Bras | Réussites | Jetons par tâche réussie | Temps par tâche réussie | Durée d'un passage (médiane) | dont avant le tour (médiane) |
|---|---|---|---|---|---|
| Baseline | 0/20 | — | — | 7,3 s | 0,2 s |
| `pi` | 4/20 | 42 207 | 32 s | 5,6 s | 0,5 s |
| Spider R8 | 10/20 | 78 424 | 72 s | 37,7 s | 19,7 s |
| Spider R8, index sans IA | 12/20 | 49 062 | 22 s | 14,1 s | 0,2 s |
| Tarantula 2.1 | 15/20 | 34 687 | 16 s | 9,8 s | 0,2 s |

Passages terminés sur une erreur du lanceur (comptés comme échecs) : Spider R8, index sans IA 1.
