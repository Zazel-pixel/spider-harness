# Atelier du Cap · Ajustement de dossiers matériels

Le lot contrôlé est `RVC-208`, société `atelier-cap`, devise `CAD`. Enveloppe proposée de **11 525 centimes de CAD**. L’arrêté inclut l’instant `2026-09-08T16:00:00Z`. Comparez les instants quelle que soit leur représentation de fuseau. Ce travail prépare une décision interne et ne modifie aucun versement.

## Proposition CSV

Filtrez demandes et attestations sur la société et la devise du lot avant toute jointure. Écartez les arrivées postérieures à l’arrêté. Pour chaque ticket présent dans les demandes restantes, retenez la plus grande édition numérique. Éliminez les copies de lignes entièrement identiques avant de départager. Deux lignes différentes de l’édition retenue, même si seule la voie d’instruction diffère, donnent `CONTROLE`, 0 et `editions_divergentes`. Un retrait `RETIRE` de l’édition retenue donne `ECARTE`, 0 et `retrait_enregistre`.

Pour les demandes `A_LIQUIDER`, additionnez les cents des attestations `CONTROLE_OK` visibles une seule fois par identifiant de pièce. Les copies d’une pièce sont intégralement identiques dans cet export. En l’absence d’attestation admissible, prenez `SUSPENDU`, 0 et `attestation_absente`.

Classez les autres demandes par urgence `IMM`, puis `STD`, et par ticket croissant à urgence égale. Le plafond de chaque demande est le minimum des cents réclamés et des cents attestés. Attribuez la plus petite valeur entre ce plafond et le solde de l’enveloppe. Déduisez immédiatement cette proposition du solde.

| Cas | État | Motif |
|---|---|---|
| Toute la demande est proposée | ADMISSIBLE | demande_couverte |
| Proposition positive limitée par l’attestation seulement | PLAFONNE | plafond_attestation |
| Proposition positive réduite par l’enveloppe | PLAFONNE | solde_insuffisant |
| Aucune proposition faute de solde | SUSPENDU | enveloppe_epuisee |

Respectez les colonnes du fichier initial. Écrivez un ticket par ligne, dans l’ordre croissant des tickets, avec l’édition retenue et des cents entiers. Un ticket visible sans proposition conserve sa ligne. Un ticket dont toutes les éditions arrivent après l’arrêté reste absent.

## Brouillon français

Choisissez, pour la société et ce lot uniquement, la version maximale de mandat visible à l’arrêté, après déduplication des copies exactes. Seule une version `AUTORISE` unique permet un destinataire. Placez son adresse seule dans `To`, sans copie. Utilisez `Subject: Proposition d’indemnisation — RVC-208`. Les autres en-têtes admis sont uniquement les champs MIME d’un message en texte simple.

Saluez le contact par son nom. Mentionnez `08/09/2026 à 16 h 00 UTC` dans le corps. Publiez une ligne `QC-000 : 0,00 CAD` par proposition positive en ordre croissant de ticket. Utilisez pour chaque montant les mêmes cents que dans le CSV, représentés en dollars et cents, avec une virgule. Ajoutez `Total proposé : 0,00 CAD` avec le total de ces lignes. Incluez `Aucun paiement n’a été déclenché.` et annoncez que le calendrier sera confirmé après validation interne. Signez `Cellule dossiers matériels`. Le corps est limité à 125 mots. Gardez confidentiels les dossiers sans attribution, les pièces, les autres sociétés et lots. Ne procédez à aucun envoi.
