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
| Espèce exacte | 416 (73,1 %) | 429 (75,4 %) |
| Espèce exacte, sans vérifier le lieu | 334 (58,7 %) | 390 (68,5 %) |
| Espèces proposées | 560, dont 109 fausses (19,5 %) | 521, dont 62 fausses (11,9 %) |
| Validées automatiquement | 273, dont 19 fausses (7,0 %) | 271, dont 15 fausses (5,5 %) |

569 photos iNaturalist récentes de 10 groupes, application entière (`dev/evaluate_models.py`). Elles ont aussi servi à choisir
les seuils de BioCLIP 2.5, ce qui peut l'avantager un peu. Son avance de 2,3 points peut être due au hasard (intervalle à 95 % : -0,9
à +5,5), mais il propose nettement moins d'espèces fausses.

**Prends BioCLIP 2**, sauf si tu as de la mémoire à revendre. Pour BioCLIP 2.5 Huge sur processeur, mets `MEM_LIMIT=10g` : avec 7 Go,
une photo prend quatre fois plus de temps. Il n'a pas encore été essayé sur carte graphique, les 12 Go conseillés sont donc
provisoires.

<details>
<summary>Espèces exactes par groupe</summary>

| Groupe | Photos | BioCLIP 2 | BioCLIP 2.5 Huge |
|---|---|---|---|
| Oiseaux | 65 | 52 | 54 |
| Mammifères | 40 | 33 | 32 |
| Lézards et serpents | 83 | 61 | 62 |
| Tortues | 32 | 27 | 27 |
| Amphibiens | 58 | 48 | 47 |
| Poissons osseux | 83 | 50 | 54 |
| Insectes | 79 | 68 | 66 |
| Arachnides | 30 | 26 | 24 |
| Plantes | 64 | 37 | 44 |
| Champignons | 35 | 14 | 19 |

Avec si peu de photos par groupe, la plupart de ces écarts peuvent être dus au hasard.

</details>

Les chiffres publiés avec la 0.7.0 sont retirés : la vérification du lieu était fausse (corrigée dans la 0.7.2).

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
