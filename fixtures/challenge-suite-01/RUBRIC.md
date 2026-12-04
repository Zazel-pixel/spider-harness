# Épreuves métier scellées

| Épreuve | Domaine | Contrôles indépendants |
|---|---|---|
| `stock-reservation-events` | Code | Identités et rejeu, amendements sous capacité, traitement atomique et ordre de sortie. |
| `library-room-windows` | Code | Révisions à date, conflits et annulations, union des intervalles, durée minimale et conservation du dernier export valide. |
| `claims-payment-adjustments` | Assurance | Versions et événements tardifs, franchise puis quote-part et arrondi puis plafond, concordance par devise et confidentialité. |
| `department-budget-close` | XLSX | Rapprochement de plusieurs sources à la date de clôture, formules et caches, lignes protégées et conservation des sources. |

Chaque modèle reçoit une copie fraîche du dossier de travail. La consigne et les règles font partie du dossier d’évaluation. L’oracle s’exécute sous Bubblewrap. Les scripts de calibration, les références et les variantes restent en dehors des dossiers remis aux modèles. Le manifeste scelle la consigne, l’oracle et tous les fichiers de départ.

La campagne à trois bras utilise Haiku pour Gamma, Haiku seul et Pi. Trois essais font tourner l’ordre des bras pour chaque épreuve. Les rapports indiquent les clôtures vérifiées, les jetons Haiku, les jetons tous modèles et la durée. Les comparaisons de consommation à qualité équivalente utilisent les paires qui clôturent, et les passages échoués restent dans les journaux.
