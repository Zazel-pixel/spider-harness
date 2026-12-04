# Arrêté frigorifique

Arrêté inclus 2036-11-18T18:00:00Z. Comparer les instants en UTC, les dates d'effet et d'incident comme des dates civiles. Codes sensibles à la casse. Dédoublonner les lignes identiques.

Barèmes de même garantie et monnaie, publiés au plus tard à l'arrêté, effet au plus tard à l'incident. Garder l'effet le plus récent puis la version numérique maximale. Aucun : SANS_BAREME. Ex æquo distincts : BAREME_CONFLIT.

Par dossier/pièce, garder la révision numérique maximale reçue au plus tard à l'arrêté. Ex æquo distincts : PIECE_CONFLIT (même si les états diffèrent). Les motifs du barème priment. Sinon sommer les montants signés COMPTABILISE, borner à zéro (brut), déduire la franchise et borner à zéro. Multiplier par taux_pct/100, arrondir au centime (demi vers le haut) puis plafonner.

CSV trié par ref : entiers pour CALCULE/PROPOSITION, les six chiffres vides pour REVUE. JSON : `arrete` (ISO tel qu'écrit), `proposes`, `revues`, `dossiers_revue` (refs triées), `devises`. Par monnaie présente : `proposes`, `revues`, `brut`, `versement`. Montants en unités mineures, totaux des lignes CALCULE sans conversion.
