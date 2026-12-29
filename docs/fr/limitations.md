# Sécurité et limites connues

[Retour au README](../../README.fr.md)

## Sécurité

- **Immich par son API publique seulement** : aucun accès à sa base, ses fichiers ou ses conteneurs.
- **Ne peut pas supprimer une photo** : la clé API n'a ni `asset.delete` ni `asset.upload`. S'il manque une permission, l'outil
  passe en lecture seule ; s'il y en a une de trop, il le signale.
- **Rien n'est écrit par défaut** (`DRY_RUN=true`).
- **Tes tags et textes restent à toi** : l'outil ne retire que ce qu'il a écrit, et ne modifie que son propre bloc `⟦nature⟧`
  dans la description.
- **Tout peut être annulé** : **Paramètres > Source des photos > Annuler ce qui a été écrit dans Immich**, ou
  `taxonero uninstall --apply`.
- **Une mise à jour d'Immich ne casse rien** : si son API a changé de façon gênante, l'outil passe en lecture seule.
- **La clé API** ne revient jamais dans le navigateur et n'est pas dans les sauvegardes.
- **Dashboard** protégé par un mot de passe, qui circule en clair : hors d'un réseau de confiance, utilise un proxy TLS et règle
  `FORWARDED_ALLOW_IPS`.

## Identification

- Les modèles connaissent mieux les espèces très photographiées. Araignées, poissons et champignons sont leurs points faibles.
- Les animaux sont mieux trouvés que les plantes et les insectes, dont la catégorie est parfois fausse (une algue prise pour un
  lichen).
- Une vidéo est analysée sur une seule image : un animal qui apparaît plus tard est manqué.
- Environ la moitié des chiens ne sont pas reconnus comme domestiques. Une espèce qui peut être confondue avec une espèce
  domestique (loup, chat sauvage, sanglier…) n'est jamais validée seule.
- Les RAW et HEIC sont identifiés sur leur aperçu.
- Si GBIF est en panne, ce que tu identifies à la main n'est pas comparé au lieu. Réanalyse la photo plus tard.

## Immich

- Les cadres ne se voient que dans Taxonero : Immich n'a pas d'extensions.
- Immich 3.3.5 peut perdre une modification sur deux faites en même temps sur une photo. L'outil espace ses écritures, les
  vérifie, et laisse tranquille pendant 10 minutes une photo que tu viens de modifier.
- Un tag retiré à la main dans Immich est remis par la vérification quotidienne. Rejette plutôt la détection dans Taxonero.

## Autres

- Le fond de carte vient d'OpenStreetMap, par Internet.
- **Paramètres > Journal** garde les 2000 derniers avertissements et erreurs. Le journal complet est dans `docker logs`.
- Certains RAW pris avec l'appareil tourné étaient analysés couchés jusqu'à la 0.5.6. La mise à jour a tourné les cadres, mais
  une espèce fausse doit être réanalysée : les photos sont listées dans **Paramètres > Journal**.
