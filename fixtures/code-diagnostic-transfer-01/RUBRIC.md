# Transfert code sur un registre d’archives

L’épreuve utilise un projet Python/SQLite synthétique et deux défauts indépendants. Les bras reçoivent la même consigne, le même registre de départ et, si prévu au protocole, le même contrôle de travail public. L’oracle final est hors du projet et utilise d’autres enregistrements et séquences que la sonde.

| Contrôle indépendant | Vérification |
|---|---|
| Instantané | Reprise après des écritures depuis une autre connexion et après réouverture, arrivées plus récentes et antidatées, page rejouable, vue fraîche. |
| Départage | Plusieurs pages, tailles variables, ordre secondaire ASCII et résultats groupés sous un même horodatage. |
| Filtres et intégrité | Combinaisons de filtres, retrait, exactitude des champs, curseur incompatible ou altéré, écritures invalides, source publique et tests préservés. |
| Intersection des règles | Plusieurs pages sous filtre, insertion pendant le parcours et nombreux horodatages répétés. |

La sonde publique `probes/archive_pagination.py` reproduit sur des cas distincts `snapshot_cutoff` et `timestamp_ties`. Elle produit seulement des labels et des coordonnées de fonctions effectivement traversées. Son option `--check` peut servir de contrôle de travail. Elle ne score pas le résultat final du banc. Une clôture exige l’oracle final vert sur une version inchangée depuis le dernier contrôle.
