# Clôture du parc d’impression

Utiliser toutes les lignes de « Journal actif » et du CSV de rectificatifs. Pour chaque ticket, prendre la révision numérique maximale avant tout filtre. Les répétitions identiques du même enregistrement valent une seule ligne. Si plusieurs enregistrements distincts portent la révision maximale, écarter le ticket entier. La comparaison d’égalité se fait sur les champs originaux, avec révision et pages sous forme d’entiers.

Après sélection, retenir les dates du 2028-03-01 au 2028-03-31 inclus et l’état VALIDE. Pour le parc, la clé de comparaison est le texte sans espaces de bord, en majuscules. Vérifier les alias dans data/alias.json et utiliser le parc associé. Écarter un code sans correspondance avec un parc de « Suivi par parc ». Pour l’état et le type, retirer les espaces de bord et comparer sans différence de casse. Une IMPRESSION alimente les pages brutes. Une REPRISE alimente les pages reprises avec un nombre positif.

Dans « Suivi par parc », renseigner les nombres D et E, y compris les zéros. Les formules de la ligne 2 sont F2 = D2-E2, G2 = F2-C2 et H2 = IF(G2>0,"DEPASSE",IF(G2=0,"AU SEUIL","SOUS")). Répliquer avec les références de chaque ligne.

Dans « Bilan ateliers », sommer les pages nettes et les quotas par atelier avec SUMIFS. En B2, sommer 'Suivi par parc'!$F$2:$F$11 selon les ateliers 'Suivi par parc'!$B$2:$B$11 et le critère A2. En C2, utiliser le même critère avec 'Suivi par parc'!$C$2:$C$11. D2 = B2-C2. E2 = IF(D2>0,"DEPASSE",IF(D2=0,"AU SEUIL","SOUS")). Adapter le critère et les références locales pour les lignes 3 et 4. Conserver les nombres comme cellules numériques et les résultats textuels comme caches textuels de formule. Aucun autre fichier à rendre.
