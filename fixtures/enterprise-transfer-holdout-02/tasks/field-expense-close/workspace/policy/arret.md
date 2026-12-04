# Arrêté des dépenses d’intervention

Les dates d'arrêté et le mois ainsi que les deux états financiers exacts sont dans data/arrete.json. Le classeur contient Mouvements et Caps. L'apport data/rectificatifs.csv complète Mouvements.

Après projection sur référence, révision, date de saisie, mois, unité, compte, état et centimes, dédupliquer exactement les lignes, y compris entre les deux sources. Compter au diagnostic Hors délai toutes les lignes distinctes saisies après l'arrêté inclus puis les écarter. Par référence, garder la plus grande révision restante. Plusieurs lignes distinctes à égalité génèrent un seul Conflit et aucune écriture. Ensuite seulement, ignorer les gagnants d'un autre mois ou d'un état non financier. Une référence gagnante financière du mois dont la paire unité/compte n'existe pas dans Caps compte une fois dans Hors périmètre et n'est pas imputée. Les références, états, unités et comptes sont sensibles à la casse.

Par ligne de Caps, dans le même ordre de lignes pour Soldes, inscrire la somme des charges et celle des avoirs signés en centimes. Les trois cellules net, disponible et statut sont des formules : charge + avoir, plafond de la ligne correspondante de Caps moins net, puis IF(disponible<0,"ALERTE","DANS"). Le montant disponible nul est DANS. Une enveloppe sans écriture vaut zéro de charge et d'avoir.

Dans Pointage, les lignes d'unité suivent leur première apparition dans Caps. Utilisez des formules SUM pour leurs net et disponible, portant exactement sur toutes leurs lignes de Soldes, même non contiguës. La ligne TOTAL additionne les lignes d'unité. Renseigner les trois diagnostics selon leurs libellés existants. Les formules des deux feuilles doivent être présentes avec leurs caches de résultat corrects. Le total de Pointage doit rapprocher les valeurs de Soldes.

Zones modifiables : Soldes!C2:G7, Pointage!B2:C5 et Pointage!B8:B10. Laissez intacts les autres cellules, autres onglets, paramètres, structure du classeur et sources. Tous les montants sont des centimes entiers.
