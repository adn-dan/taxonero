# Modèles et précision

[Retour au README](../../README.fr.md)

## Quel modèle choisir

Deux modèles au choix, dans **Paramètres > Modèles d'IA**. La page en conseille un pour ton matériel. Changer de modèle ne réanalyse
rien tout seul.

| | BioCLIP 2 (par défaut) | BioCLIP 2.5 Huge |
|---|---|---|
| Téléchargement | ~4,5 Go | ~7,6 Go |
| Temps de l'identification, sur processeur | 1 | environ 2 fois plus long |
| Mémoire, sur processeur | 6,3 Go | 8,1 Go |
| Espèce exacte | 411 (73,0 %) | 416 (73,9 %) |
| Espèce exacte, sans vérifier le lieu | 333 (59,1 %) | 371 (65,9 %) |
| Espèces proposées | 531, dont 90 fausses (16,9 %) | 491, dont 58 fausses (11,8 %) |
| Validées automatiquement | 258, dont 14 fausses (5,4 %) | 252, dont 7 fausses (2,8 %) |

563 photos iNaturalist récentes de 10 groupes, qui n'ont servi à aucun réglage, application entière (`dev/evaluate_models.py`). Les
deux modèles trouvent autant d'espèces : l'écart de 0,9 point peut être dû au hasard (intervalle à 95 % : -2,1 à +3,9). BioCLIP 2.5
Huge en propose moins de fausses, et laisse plus de photos au genre ou à la famille.

**Prends BioCLIP 2**, sauf si tu as de la mémoire à revendre et veux moins d'erreurs. Pour BioCLIP 2.5 Huge sur processeur, mets `MEM_LIMIT=10g` : avec 7 Go,
une photo prend quatre fois plus de temps. Il n'a pas encore été essayé sur carte graphique, les 12 Go conseillés sont donc
provisoires.

<details>
<summary>Espèces exactes par groupe</summary>

| Groupe | Photos | BioCLIP 2 | BioCLIP 2.5 Huge |
|---|---|---|---|
| Oiseaux | 63 | 54 | 56 |
| Mammifères | 39 | 33 | 34 |
| Lézards et serpents | 85 | 66 | 64 |
| Tortues | 32 | 25 | 23 |
| Amphibiens | 56 | 40 | 40 |
| Poissons osseux | 84 | 50 | 53 |
| Insectes | 77 | 62 | 66 |
| Arachnides | 29 | 24 | 23 |
| Plantes | 64 | 36 | 36 |
| Champignons | 34 | 21 | 21 |

Avec si peu de photos par groupe, la plupart de ces écarts peuvent être dus au hasard.

</details>

Ces chiffres remplacent ceux de la 0.7.0, faussés par un défaut de la vérification du lieu (corrigé dans la 0.7.2). Mêmes photos,
mêmes réglages.

Plus de détails sur BioCLIP 2.5 Huge :

- Sa liste publiée n'a presque ni reptiles ni poissons osseux. Taxonero ajoute 70 872 noms, téléchargés depuis
  [adn-dan/taxonero-species](https://huggingface.co/datasets/adn-dan/taxonero-species). 18 510 d'entre eux, écartés par ses
  auteurs, sont à peine testés.
- Il a ses propres seuils : une espèce est proposée à partir de 0,65 (au lieu de 0,5) et validée à partir de 0,97 (au lieu de 0,85).
- Si le conteneur manque de mémoire en le chargeant, le démarrage suivant revient à BioCLIP 2.
- Le modèle que tu quittes reste sur le disque. Pour libérer la place, arrête Taxonero et supprime son dossier dans `data/hf/hub`
  (`models--imageomics--bioclip-2` ou `models--imageomics--bioclip-2.5-vith14`).

## Modèles et données

| Usage | Source | Licence |
|---|---|---|
| Détection des animaux | [MegaDetector v6](https://github.com/microsoft/Pytorch-Wildlife) (`MDV6-apa-rtdetr-e`) | Apache 2.0 ; poids CC BY 4.0 |
| Détection des plantes, champignons et insectes | [OWLv2](https://huggingface.co/google/owlv2-base-patch16-ensemble) | Apache 2.0 |
| Identification | [BioCLIP 2](https://huggingface.co/imageomics/bioclip-2), [BioCLIP 2.5 Huge](https://huggingface.co/imageomics/bioclip-2.5-vith14) | MIT |
| Listes de noms | TreeOfLife-200M ; [taxonero-species](https://huggingface.co/datasets/adn-dan/taxonero-species) | CC0 ; CC BY 4.0 |
| Noms, observations, cartes, statut | [GBIF](https://www.gbif.org) | CC0, CC BY |
| Noms communs, chiffres | Wikidata | CC0 |
| Articles | Wikipédia, Wikispecies | CC BY-SA |
| Enregistrements | Wikimedia Commons | selon le fichier |
| Photos de référence, sexe et stade de vie | [iNaturalist](https://www.inaturalist.org) | selon la photo, auteur affiché |

Les cartes montrent où l'espèce a été signalée, pas son aire de répartition officielle.
