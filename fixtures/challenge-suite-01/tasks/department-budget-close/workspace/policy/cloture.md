# Clôture départementale

Toutes les sommes sont en centimes d’euro. Le Journal et `data/revisions.csv` contiennent les mêmes colonnes et décrivent ensemble l’historique des mouvements. `data/parametres.json` fixe le mois `mois`, la date de saisie maximale `arrete_inclus` et les deux états monétaires. Applique les règles suivantes dans l’ordre.

1. Réunis les deux sources et déduplique les lignes identiques sur les huit champs, quel que soit le fichier d’origine. Ni l’ordre des fichiers ni l’ordre des lignes ne donne de priorité. La référence et les codes restent du texte, la révision et les centimes sont des entiers.
2. Mets de côté les lignes dont `saisi_le` est strictement après `arrete_inclus`. La date de l’arrêté elle-même est incluse. Le compteur « Saisies après arrêté » est le nombre de lignes distinctes mises de côté, tous mois et états confondus.
3. Parmi les lignes visibles, conserve le numéro de révision maximal pour chaque référence. Si plusieurs lignes distinctes partagent ce maximum, écarte entièrement la référence et compte une révision en conflit, tous mois et états confondus. N’utilise pas d’ancienne version pour départager. Une référence avec des lignes seulement après l’arrêté n’a aucune version retenue.
4. Après le choix de la révision, retiens les mouvements dont `mois` correspond au mois demandé et dont l’état égale `etat_charge` ou `etat_avoir` du JSON. Une révision annulée ou provisoire ne produit aucune écriture, même si une version précédente était validée. Un changement de mois ou de service dans la dernière révision s’applique sans report.
5. Rapproche chaque mouvement retenu d’une enveloppe par la paire exacte `(service, compte)`. Un mouvement sans enveloppe ne contribue à aucun total et compte une fois dans « Mouvements hors enveloppe ». Les montants des charges sont positifs et ceux des avoirs négatifs dans les sources. Garde leur signe, sans conversion ni arrondi.

## Écritures dans le classeur

Dans `Cloture`, les lignes 2 à 13 suivent l’ordre des `Enveloppes`. Inscris en C la somme des charges et en D la somme des avoirs de chaque paire, ou 0 s’il n’y en a pas. En E, calcule le net par `=C2+D2` à la première ligne et ajuste les références pour chaque ligne. En F, calcule le solde par `=Enveloppes!D2-E2` puis recopie le principe ligne par ligne. En G, utilise `=IF(F2<0,"DEPASSE","OK")` selon le même principe. Un solde nul est `OK`.

Dans `Synthese`, les services sont dans l’ordre de `Cloture`. Chaque service occupe trois lignes contiguës, en commençant par 2 à 4. En B et C, utilise `SUM` sur le bloc du service dans les colonnes E et F de `Cloture`, respectivement. Par exemple, la première ligne a `=SUM(Cloture!E2:E4)` et `=SUM(Cloture!F2:F4)`. Dans la ligne TOTAL (ligne 6), utilise `=SUM(B2:B5)` et `=SUM(C2:C5)`. En B9, B10 et B11, écris les nombres de références en conflit, de mouvements hors enveloppe et de saisies après arrêté, respectivement.

Calcule et conserve le cache de toutes les nouvelles formules. Le modèle de classeur et le Guide identifient les zones à renseigner. Ne modifie ni les données hors de ces zones, ni les sources, ni les noms ou l’ordre des onglets.
