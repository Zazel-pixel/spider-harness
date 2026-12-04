# Clôture administrative des remboursements de navettes

Date de connaissance inclusive : `2031-04-15`. Dans le registre et dans les justificatifs, écarter les lignes connues après cette date, puis sélectionner la plus forte révision numérique par référence. Dédupliquer les lignes exactement identiques avant de comparer. Deux variantes distinctes de même révision maximale restent contradictoires. Ne jamais reprendre une version plus ancienne.

## Registre

Conserver exactement l’en-tête du CSV fourni. Une ligne par référence visible du registre, par référence croissante. La colonne `revision` conserve la révision maximale même en cas de conflit. Écrire `date_trajet` au format ISO d’après la révision retenue, ou laisser vide si le registre lui-même est contradictoire.

Appliquer le premier cas qui convient :

1. Révision du registre contradictoire : `A_CLARIFIER`, motif `REVISION_CONTRADICTOIRE`.
2. Demande retirée (`RETIRE`) : `CLOS`, motif `DEMANDE_RETIREE`.
3. Le motif doit être `ANNULATION` ou un `RETARD` d’au moins 45 minutes. Sinon : `CLOS`, motif `HORS_REGLES`.
4. Justificatif sélectionné contradictoire : `A_CLARIFIER`, motif `JUSTIFICATIF_CONTRADICTOIRE`.
5. Justificatif absent ou différent de `OK` : `EN_ATTENTE`, motif `JUSTIFICATIF_MANQUANT` dans les deux cas.
6. Calculer le brut sur `debite_cents` : 100 % pour une annulation, 50 % pour un retard. Arrondir au centime le plus proche, avec les demis à l’entier supérieur. Plafonner le brut arrondi à 4 800 cents, déduire `avoir_cents`, puis ramener un solde négatif à zéro. Un solde nul donne `CLOS`, motif `SOLDE_NUL`. Un solde positif donne `ELIGIBLE`, motif `REMBOURSEMENT_PROVISOIRE`.

`montant_cents` reçoit l’entier positif pour `ELIGIBLE` et reste vide dans les autres cas. Pour `prochaine_action`, inscrire `2031-04-18` pour la revue interne d’une proposition éligible, `2031-04-22` comme date limite de transmission d’un relevé lisible, `2031-04-23` pour l’échéance de vérification d’une ambiguïté. Laisser vide si le dossier est clos.

## Brouillon externe

Utiliser un courriel UTF-8 en texte brut (`Content-Type: text/plain; charset=UTF-8`), sans copie ni pièce jointe. Champ `From` : `suivi.navettes@example.invalid`. Dans `To`, utiliser l’adresse seule de l’unique contact `SUIVI` autorisé du demandeur du fil et valide à la clôture (`valide_du` inclus, `valide_avant` exclu). Le champ `Subject` contient la référence `NC-500` et le mot « remboursement ». Ne pas ajouter de date d’envoi ni d’identifiant de message.

Écrire un texte professionnel en français de 90 à 180 mots (corps seul), avec salutation et formule de fin. Traiter les seules demandes du fil. Pour qu’elles soient faciles à relire, consacrer un paragraphe par dossier, dans l’ordre du fil. Commencer chacun sur sa propre ligne par `référence — Éligible :`, `référence — À clarifier :`, `référence — En attente :` ou `référence — Clos :`, selon l’état retenu. Reprendre la date du trajet si le registre a pu la fixer et citer sa prochaine échéance, au format `AAAA-MM-JJ`. Dans chaque paragraphe, ne citez pas d’autre date de dossier.

Pour une proposition éligible, indiquer son montant provisoire en euros avec deux décimales et préciser que la date est celle d’une revue interne. Pour une ambiguïté, annoncer une vérification sans choisir de version. Pour un justificatif manquant ou illisible, demander un relevé de trajet lisible avant l’échéance. Ne mentionner aucun montant pour ces deux états. Ne promettre ni remboursement effectué ni virement, ne donner aucun nom de code interne, identifiant demandeur, coordonnées bancaires, en-tête en copie ou ancienne adresse. Ne conserver dans `out/` que les deux livrables demandés.
