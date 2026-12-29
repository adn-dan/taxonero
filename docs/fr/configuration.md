# Configuration

[Retour au README](../../README.fr.md)

La plupart des réglages sont dans la page **Paramètres** et passent avant l'environnement. `DRY_RUN` et le mot de passe restent
dans l'environnement. Chaque variable est expliquée dans [`.env.example`](../../.env.example).

## Sources de photos

**Immich** par défaut. Avec `SOURCE=local`, un dossier monté sur `/photos` (`PHOTOS_DIR`), accessible en écriture à
l'utilisateur du conteneur :

```yaml
    volumes:
      - ./data:/data
      - /chemin/de/mes/photos:/photos
```

Les résultats vont dans un fichier XMP à côté de chaque photo (mots-clés hiérarchiques et description), lu par digiKam,
darktable, Adobe Bridge, Immich, et Lightroom Classic pour les RAW. Formats : JPEG, PNG, WebP, TIFF, HEIC et RAW. Pas de
vidéos, et les photos de personnes ne sont pas reconnues.

L'**édition de bureau** peut aussi lire la bibliothèque d'un logiciel photo, sans jamais la modifier :

| Logiciel | À régler dedans |
|---|---|
| darktable | Préférences > stockage : rechercher les fichiers XMP modifiés au démarrage |
| Lightroom Classic | écriture automatique des modifications en XMP, puis Métadonnées > « Lire les métadonnées à partir du fichier ». Fermé pendant la lecture |
| RawTherapee | Préférences > Métadonnées : synchronisation des fichiers XMP sur « lecture » |
| RapidRAW | synchronisation XMP activée |
| Apple Photos | ouvre cette bibliothèque dans Photos, et autorise Taxonero à le contrôler |

À savoir :

- **Lightroom** ne lit ainsi que les mots-clés des RAW, pas ceux des JPEG, TIFF, HEIC ou DNG. Testé sur un catalogue
  reconstitué, pas avec Lightroom lui-même.
- **RapidRAW** ne retire jamais un mot-clé lu dans un XMP. Non testé avec RapidRAW lui-même.
- **darktable** réécrit ses XMP quand tu retouches une photo : accepte d'abord le rechargement au démarrage.
- **Apple Photos** n'a ni mots-clés hiérarchiques ni fichier XMP : Photos écrit lui-même les mots-clés. Non testé sur un Mac.

**Plusieurs sources** à la fois : **Paramètres > Source des photos > Autres sources**. Chacune garde ses photos et reçoit ses
résultats. En retirer une masque ses photos et leurs relectures, qui reviennent si tu la remets.

## Options principales

| Variable | Défaut | Effet |
|---|---|---|
| `DRY_RUN` | `true` | n'écrit rien, ni dans Immich ni dans les XMP |
| `CLASSIFIER_MODEL` | `bioclip-2` | ou `bioclip-2.5-huge` ([lequel ?](models.md#quel-modèle-choisir)) |
| `DEVICE` | `auto` | `cpu`, `cuda`, `xpu` ou `mps` |
| `ANALYSIS_WINDOW` | | heures d'analyse, par exemple `01:00-07:00` |
| `AUTO_CONFIRM` | `rule` | `calibrated`, `fixed` ou `off` (voir plus bas) |
| `DETECTION` | `auto` | `manual` : tu traces les cadres, eux seuls sont identifiés |
| `DETECT_GROUPS` | `animal,plant,fungus` | groupes à chercher |
| `SKIP_PEOPLE` | `true` | ignore les photos où Immich a reconnu quelqu'un |
| `SKIP_RAW_TWINS` | `true` | le RAW d'un JPEG reçoit ses tags sans être analysé |
| `ANALYZE_VIDEOS` | `true` | analyse l'image clé des vidéos |
| `EXCLUDE_EXTINCT` | `true` | écarte les espèces surtout connues par des fossiles |
| `HIDE_ABSENT` | `false` | écarte les espèces jamais vues dans la zone |
| `FULL_IMAGE_FALLBACK` | `false` | identifie la photo entière si aucun sujet n'est trouvé |
| `GBIF_LOCAL` | `true` | copie locale des noms de GBIF (~1,5 Go), deux fois plus rapide |
| `NAMES_LANG` | interface | langue des tags et descriptions |
| `BACKUP_KEEP` | `7` | sauvegardes quotidiennes gardées |
| `PUID`, `PGID` | `1000` | utilisateur du conteneur, propriétaire de `./data` |

### Validation automatique

Avec `rule`, une détection est validée quand sa confiance atteint 0,85 (0,97 avec BioCLIP 2.5 Huge), que l'espèce est observée à proximité
et qu'aucun autre candidat ne dépasse 5 %. Après 100 relectures, le seuil mesuré sur les tiennes le remplace s'il est plus
strict. Les araignées et les poissons ne sont jamais validés seuls, jusqu'à ce que 10 relectures d'un groupe montrent que le
modèle y est fiable.

5 % de ces cas sont laissés exprès à relire (`AUTO_CONFIRM_AUDIT`, filtre « Audit »), pour mesurer les erreurs.

## Ligne de commande

Avec Docker : `docker exec taxonero taxonero …`

```
taxonero check                 compatibilité avec le serveur Immich
taxonero scan                  photos nouvelles ou modifiées
taxonero analyze [--limit N]   détection et identification
taxonero sync [--apply]        écrit les résultats (à blanc sans --apply)
taxonero uninstall [--apply]   retire d'Immich tout ce que l'outil y a écrit
taxonero calibrate             seuil de validation mesuré sur tes relectures
taxonero reanalyze PORTÉE      remet en file : failed (échecs), outdated (autre modèle), all, ou located
taxonero serve                 dashboard et boucle automatique (par défaut)
```

`reanalyze` ne touche jamais à ce que tu as relu. `located` prend les photos qui ont un lieu, et c'est la seule portée à
reprendre les validations automatiques.

## Sauvegarde

Tes relectures ne sont que dans `data/taxonero.sqlite`. Une copie est faite chaque jour dans `data/backups/`, sans la clé
Immich : inclus ce dossier dans tes propres sauvegardes.

Pour restaurer : arrête le conteneur, copie une sauvegarde à la place de `data/taxonero.sqlite`, redémarre, et remets la clé
API.
