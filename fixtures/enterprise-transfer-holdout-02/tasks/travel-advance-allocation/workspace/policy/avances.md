Retenir les lignes connues au 2035-02-14 inclus. Fusionner les copies exactes. Pour chaque avance, prendre la révision numérique maximale visible. Si ses lignes distinctes se contredisent, reporter l’avance en conflit et l’écarter avant le filtre d’état. Garder ensuite seulement approved.

Ordonner les avances par urgent puis standard, puis par identifiant croissant dans chaque priorité. Attribuer par ligne au plus la demande et le solde de son service. Garder les avances à zéro. Le reste vaut demande moins attribution.

Le JSON contient arrete, montant_attribue_cents, conflits triés et services. Chaque enveloppe figure dans services, même inutilisée, avec les entiers granted et shortfall.
