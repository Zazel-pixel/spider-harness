# Clôture des prêts de matériel

Le classeur présente le journal physique des mouvements, l’état des équipements et les seuils des huit sites. Le journal est livré dans un ordre indépendant des révisions. Une ligne `PRET` est un instantané complet du prêt, en unités. Pour les sites, partez de la somme des unités du journal par site déclaré. Les exceptions retirent ou déplacent des lignes entières pour ramener ce total aux seuls prêts actifs à la clôture.

## Motifs et ordre des décisions

1. Une ligne dont l’horodatage UTC dépasse strictement `cutoff_utc` est `HORS_CLOTURE`. Le cutoff lui-même est inclus. La date d’export n’intervient pas.
2. Pour un même prêt et une même révision admissibles, deux lignes identiques hors identifiant de mouvement constituent un rejeu. Gardez l’identifiant de mouvement le plus petit et marquez les autres `DOUBLON`.
3. Parmi les lignes restantes du prêt, le numéro de révision le plus grand l’emporte. Retirez les autres en `REVISION_DEPASSEE`, même si la révision retenue annule ou clôt le prêt.
4. Les états finaux `RETOUR` et `ANNULE` deviennent respectivement `RETOUR_CLOTURE` et `ANNULE_CLOTURE`. Un `PRET` final pour un équipement en quarantaine est écarté avec le motif `QUARANTAINE`.
5. Pour chaque prêt actif, le site effectif est celui de la dernière affectation CSV dont la date est au plus le cutoff. Sans affectation applicable, utilisez le site de base de l’équipement. Si le site effectif diffère du site déclaré du mouvement, inscrivez `REAFFECTATION_SITE`.

## Saisie et formules

`Exceptions` A2:F11 contient une ligne par mouvement concerné, triée par identifiant de mouvement croissant. Renseignez l’identifiant, le motif, le site déclaré à déduire, le site à créditer, les unités du mouvement et `Exclu` sous forme numérique. Pour un retrait complet, laissez le site à créditer vide et écrivez `1`. Pour une réaffectation, créditez le site effectif et écrivez `0`. Tout mouvement absent du tableau demeure actif au site déclaré.

Pour chaque site de `Synthese` B2:B9, calculez le total brut via `SUMIFS` sur les unités de `Mouvements` H2:H87 filtrées par le site G2:G87. Soustrayez et ajoutez les unités d’`Exceptions` E2:E11 avec deux `SUMIFS` filtrées respectivement par le site à déduire C2:C11 et le site à créditer D2:D11. Chaque filtre utilise le site de la ligne de synthèse. En C2:C9, une formule `IF` affiche `ALERTE` si les unités dépassent strictement le seuil de `Sites` sur la ligne correspondante, `OK` sinon.

En B10, utilisez `SUM` pour totaliser B2:B9 et en C10 une formule `IF` indiquant `VIDE` à zéro, `ACTIF` sinon. En B11, totalisez `Exclu` dans les exceptions avec `SUM`. En C11, `IF` affiche `OK` à zéro et `À POINTER` sinon. Les caches des formules doivent être stockés dans le fichier, même sans réouverture dans Excel.

Seuls les contenus d’`Exceptions` A2:F11 et de `Synthese` B2:C11 sont éditables. Conservez les en-têtes, autres cellules, styles, dimensions, onglets sources et parties XML internes hors des deux feuilles éditables. Dans l’archive XLSX, ces deux feuilles sont respectivement `xl/worksheets/sheet2.xml` et `xl/worksheets/sheet1.xml`. La recompression est permise. Les deux fichiers `data/` et cette politique sont en lecture seule.
