# Deux épreuves synthétiques de difficulté moyenne

Chaque bras part de la même copie. Le vérificateur indépendant s’exécute sous Bubblewrap. Les résultats distinguent contrôle réussi, clôture, jetons Haiku, jetons tous modèles et durée. Le banc conserve les sorties et les échecs.

| Épreuve | Dossier | Contrôles indépendants |
|---|---|---|
| `returns-ledger-replay` | 54 fichiers, dont 19 modules fonctionnels | Six familles sur 18 graines, rejeu CLI multi-lots, ordre des révisions, état transactionnel, plafonds et disposition des retours |
| `monthly-service-invoice` | Classeur de quatre onglets, 90 lignes, journal d’événements, référentiel et politique métier | Révisions, période, crédits, exclusions, arrondis, chiffres du JSON et des onglets, formules et caches, préservation des sources |

Pour chaque épreuve, les auteurs ont vérifié trois états sur des copies isolées. Le brouillon et une correction partielle échouent. La référence passe. Le rapprochement du classeur avec l’outil Gamma a aussi passé le contrôle sur une copie de 89 éditions. Seuls le sujet, le brouillon et le vérificateur figurent dans la suite.
