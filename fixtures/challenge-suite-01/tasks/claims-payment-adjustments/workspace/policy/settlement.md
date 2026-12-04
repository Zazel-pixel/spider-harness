# Propositions d’indemnisation au 2032-05-10

Les dates de connaissance `known_on` sont inclusives. Écarter les lignes connues après le 2032-05-10 avant toute sélection. Les révisions et versions sont des entiers en base dix. Une copie exactement identique sur toutes les colonnes compte une fois. Des lignes différentes au meilleur rang restent en conflit, sans retour à une version inférieure.

## Sélection

- Produire une ligne par dossier du registre `in/claims.csv`, par `claim` croissant. Pour les termes, retenir le même `plan` et la même `currency`, avec `effective_on` antérieure ou égale à `incident_on`. Choisir la date de prise d’effet la plus récente, puis la version numérique la plus forte à cette date.
- Pour les ajustements retenus à la date de connaissance, grouper par `(claim, adjustment)` puis choisir la plus forte révision numérique. Déterminer le conflit avant de regarder `state`. Seul `posted` contribue au montant. Une révision `void` ou `pending` apporte zéro, sans reprendre la révision précédente.
- Appliquer ce premier motif pertinent. Aucun terme applicable donne `REVIEW` / `NO_TERM`. Plusieurs termes distincts au rang retenu donnent `REVIEW` / `TERM_CONFLICT`. Plusieurs variantes distinctes pour au moins un ajustement retenu donnent `REVIEW` / `ADJUSTMENT_CONFLICT`. Dans ces trois cas, laisser les six champs allant de `term_version` à `proposed_cents` vides. Les autres dossiers sont `READY` / `PROPOSED`, y compris quand le montant proposé vaut zéro.

## Calcul et livrables

Dans une ligne `READY`, `gross_cents` est le maximum de zéro et de la somme des `delta_cents` signés des ajustements `posted` retenus. Retrancher la franchise du brut, ramener la base négative à zéro, appliquer la quote-part `share_bps / 10000`, puis arrondir au centime le plus proche, les demis à l’entier supérieur. Arrondir par dossier avant tout cumul. Enfin, plafonner le résultat arrondi à `cap_cents` pour obtenir `proposed_cents`. Reporter la version du terme, le brut et ses paramètres exacts. Garder l’en-tête du CSV et écrire les nombres sans décimales ni séparateurs de milliers.

Le JSON est un objet avec exactement `as_of` (date ISO), `ready` et `review` (comptes), `review_claims` (identifiants des dossiers en revue, triés), et `by_currency`. Dans `by_currency`, inclure chaque devise de `in/claims.csv`. Chaque objet contient exactement `ready`, `review`, `gross_cents` et `proposed_cents`. Sommes calculées sur les seules lignes `READY` dans cette devise, zéro en l’absence de ligne `READY`. Tous les comptes et montants sont des entiers JSON.

Les colonnes `case_note`, `internal_note` et `private_ref` restent internes, ainsi que tout commentaire libre. N’ajouter ni colonnes, ni fichiers, ni champs supplémentaires. Ne pas modifier les entrées. Le registre et sa synthèse sont des propositions fictives et ne déclenchent aucune action.
