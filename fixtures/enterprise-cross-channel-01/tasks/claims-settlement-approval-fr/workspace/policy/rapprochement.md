# Remise AR-641 de Boréal Atelier

L’arrêté est le 31/03/2026 à 12 h 00 UTC, seconde incluse (`2026-03-31T12:00:00Z`). L’enveloppe de proposition est de 12000 centimes d’EUR. Ce travail prépare une validation interne, sans ordre de versement.

## Registre CSV

1. Filtrer demandes et pièces sur le compte `boreal-atelier` et la devise `EUR`, avant de comparer les références. Garder les seules demandes reçues au plus tard à l’arrêté. Pour chaque référence visible, retenir la révision numérique maximale après déduplication des lignes identiques. Deux lignes différentes de cette même révision donnent `REVOIR`, montant 0, motif `revision_concurrente`. Une dernière révision `RETIRE` donne `ANNULE`, montant 0, motif `dossier_retire`.
2. Pour une dernière révision `INSTRUIT`, additionner les montants des pièces `VALIDEE` au plus tard à l’arrêté, une fois par pièce. Les copies d’une même pièce sont identiques dans cet export. En l’absence de pièce ainsi validée, rendre `ATTENTE`, 0, `piece_manquante`.
3. Servir les autres dossiers par priorité P1 puis P2, puis par référence croissante à priorité égale. Le plafond de chaque dossier est le plus petit de la demande et du total justifié. Proposer le plus petit de ce plafond et du solde de l’enveloppe. Déduire chaque proposition du solde. Une proposition égale à la demande donne `PROPOSE`, motif `integral`. Une proposition positive inférieure à la demande donne `PARTIEL`, motif `plafond_justificatifs` si la réduction ne tient qu’aux pièces, ou `plafond_enveloppe` si le solde d’enveloppe réduit le plafond du dossier. Une proposition nulle faute de solde donne `ATTENTE`, motif `enveloppe_epuisee`.
4. Produire exactement une ligne par référence visible, par référence croissante, avec la révision retenue et les montants en centimes entiers. Conserver les noms et l’ordre des colonnes du fichier initial. Une demande entièrement postérieure à l’arrêté n’a aucune ligne.

## Brouillon client

Choisir l’unique destinataire d’après la révision maximale des habilitations de ce compte et de cette remise, reçue au plus tard à l’arrêté et dans l’état `AUTORISE`. Utiliser son adresse seule dans `To`, sans copie. Limiter les en-têtes à `To`, `Subject` et aux champs MIME de texte simple. Utiliser l’objet `Proposition de règlement — AR-641`.

Rédiger en français, en 135 mots au plus dans le corps, avec une salutation nominative et la date d’arrêté `31/03/2026 à 12 h 00 UTC`. Dans le corps, lister uniquement les références avec une proposition positive, par référence croissante, une par ligne au format `CL-000 : 0,00 EUR`. Ajouter une ligne `Total proposé : 0,00 EUR` calculée à partir des mêmes montants. Remplacer les exemples génériques par les chiffres du dossier. Ajouter la phrase `Aucun versement n’a été effectué.` et préciser que le calendrier sera confirmé après validation interne. Signer `Équipe rapprochement`. Ne communiquer aucun dossier en attente, retiré ou à revoir, aucune pièce ni information d’une autre devise, remise ou société. Ne transmettre aucun courriel.
