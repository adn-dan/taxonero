<p align="center"><img src="packaging/icons/taxonero.svg" width="128" alt="Logo de Taxonero"></p>

# Taxonero

[English](README.md) · **Français**

Trouve et nomme la nature dans tes photos : oiseaux, mammifères, reptiles, amphibiens, insectes, araignées, poissons,
plantes, champignons et lichens. Tout tourne sur ta machine, sur une bibliothèque [Immich](https://immich.app), un dossier ou un
logiciel photo (darktable, Lightroom Classic, RawTherapee, RapidRAW, Apple Photos). **Tes images ne sont jamais modifiées.**

<p align="center"><a href="docs/screenshots/fr/viewer.jpg"><img src="docs/screenshots/fr/viewer.jpg" alt="Visionneuse : sujet et candidats"></a></p>

<table>
<tr>
<td width="50%"><a href="docs/screenshots/fr/compare.jpg"><img src="docs/screenshots/fr/compare.jpg" alt="Comparaison avec des photos de référence"></a></td>
<td width="50%"><a href="docs/screenshots/fr/subjects.jpg"><img src="docs/screenshots/fr/subjects.jpg" alt="Plusieurs sujets sur une photo : une carpe et une tortue"></a></td>
</tr>
<tr>
<td width="50%"><a href="docs/screenshots/fr/species.jpg"><img src="docs/screenshots/fr/species.jpg" alt="Tes espèces, par groupe"></a></td>
<td width="50%"><a href="docs/screenshots/fr/species-page.jpg"><img src="docs/screenshots/fr/species-page.jpg" alt="Page d'une espèce : carte et article"></a></td>
</tr>
<tr>
<td width="50%"><a href="docs/screenshots/fr/tree.jpg"><img src="docs/screenshots/fr/tree.jpg" alt="Tes espèces dans l'arbre du vivant"></a></td>
<td width="50%"><a href="docs/screenshots/fr/stats.jpg"><img src="docs/screenshots/fr/stats.jpg" alt="Statistiques"></a></td>
</tr>
</table>

<sub>Photos des captures : © adn-dan, tous droits réservés, sauf les photos de référence d'iNaturalist ([crédits](docs/screenshots/CREDITS.md)).</sub>

## Ce que ça fait

- **Identifie** chaque sujet d'une photo ou d'une vidéo, et vérifie que l'espèce vit là où elle a été prise.
- **Valide seul les cas sûrs** et te laisse relire les autres, vite, au clavier.
- **Construit ta collection** : une page par espèce avec tes photos, sa carte et son article, un arbre du vivant, des statistiques.
- **Écrit le résultat**, seulement si tu le demandes : tags et description dans Immich, ou fichiers XMP à côté des photos.
- Interface en 12 langues, noms d'espèces en 15.

[Toutes les fonctions](docs/fr/features.md)

## Démarrage rapide

Avec Docker, sous Linux :

```sh
git clone https://github.com/adn-dan/taxonero.git && cd taxonero
./detect-gpu.sh          # crée .env et choisit l'image pour ton matériel
nano .env                # règle DASHBOARD_PASSWORD et TZ
docker compose up -d
```

Ouvre `http://<serveur>:8765` (utilisateur `nature`) : la page te guide pour connecter Immich. La première analyse télécharge
environ 5 Go de modèles. Rien n'est écrit dans Immich tant que tu ne mets pas `DRY_RUN=false`.

Pas de serveur ? L'[édition de bureau](docs/fr/installation.md#édition-de-bureau) (Windows, macOS, Linux) se passe de Docker.
Il y a aussi un fichier d'app pour [TrueNAS SCALE](docs/fr/installation.md#truenas-scale).

Une carte graphique est conseillée, pas obligatoire : compte environ 6 s par photo sur le processeur d'un portable.

## Documentation

| | |
|---|---|
| [Fonctions](docs/fr/features.md) | relecture, rafales, comparaison, sexe et stade de vie, page publique |
| [Installation](docs/fr/installation.md) | Docker, TrueNAS, bureau, cartes graphiques, ce qui a été testé |
| [Configuration](docs/fr/configuration.md) | sources de photos, options, ligne de commande, sauvegarde |
| [Modèles et précision](docs/fr/models.md) | modèles utilisés, lequel choisir, résultats mesurés |
| [Sécurité et limites connues](docs/fr/limitations.md) | ce que l'outil peut et ne peut pas faire à ta bibliothèque |
| [Développement](docs/en/development.md) (en anglais) | tests, Immich de dev, mesures |

## Bon à savoir

- Taxonero parle à Immich par son API publique, avec une clé qui ne peut pas supprimer de photo. Tout ce qu'il écrit
  [peut être annulé](docs/fr/limitations.md#sécurité).
- L'IA se trompe, plus souvent sur les araignées, les poissons et les champignons. Ne t'y fie pas pour manger un champignon ou
  manipuler un animal.
- Projet personnel, testé avec le matériel que j'ai. [Les retours sont bienvenus](https://github.com/adn-dan/taxonero/issues).
- Avec BioCLIP 2.5 Huge, le modèle en option, Taxonero utilise sa propre liste de 70 872 noms d'espèces supplémentaires, publiée sur
  Hugging Face : [adn-dan/taxonero-species](https://huggingface.co/datasets/adn-dan/taxonero-species).

**Le nom** : Taxonero est la contraction de *taxon* et de *neuro*. En espagnol, où *-ero* désigne souvent un métier (*panadero*, le
boulanger), cela évoque aussi celui qui s'occupe des taxons.

Inspiré de [Specio](https://specio.life). Sans lien avec Immich.

## Licence

[AGPL-3.0](LICENSE). Les modèles, les données et les photos gardent [leurs propres licences](docs/fr/models.md#modèles-et-données).
