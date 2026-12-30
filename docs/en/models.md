# Models and accuracy

[Back to the README](../../README.md)

## Which model

Two models to choose from, in **Settings > AI models**. The page advises one for your hardware. Changing the model analyzes nothing
again by itself.

| | BioCLIP 2 (default) | BioCLIP 2.5 Huge |
|---|---|---|
| Download | ~4.5 GB | ~7.6 GB |
| Time of the identification, on a CPU | 1 | about 2 times longer |
| Memory, on a CPU | 6.3 GB | 8.1 GB |
| Exact species | 411 (73.0 %) | 416 (73.9 %) |
| Exact species, without checking the location | 333 (59.1 %) | 371 (65.9 %) |
| Species proposed | 531, 90 wrong (16.9 %) | 491, 58 wrong (11.8 %) |
| Confirmed automatically | 258, 14 wrong (5.4 %) | 252, 7 wrong (2.8 %) |

563 recent iNaturalist photos of 10 groups that served for no setting, whole application (`dev/evaluate_models.py`). Both models
find as many species: the gap of 0.9 points may be due to chance (95 % interval: -2.1 to +3.9). BioCLIP 2.5 Huge proposes fewer
wrong ones, and leaves more photos at the genus or the family.

**Take BioCLIP 2** unless you have memory to spare and want fewer mistakes. For BioCLIP 2.5 Huge on a CPU, set `MEM_LIMIT=10g`: with 7 GB, a photo takes
four times longer. It has not been tried on a GPU yet, so the 12 GB advised are provisional.

<details>
<summary>Exact species per group</summary>

| Group | Photos | BioCLIP 2 | BioCLIP 2.5 Huge |
|---|---|---|---|
| Birds | 63 | 54 | 56 |
| Mammals | 39 | 33 | 34 |
| Lizards and snakes | 85 | 66 | 64 |
| Turtles | 32 | 25 | 23 |
| Amphibians | 56 | 40 | 40 |
| Bony fish | 84 | 50 | 53 |
| Insects | 77 | 62 | 66 |
| Arachnids | 29 | 24 | 23 |
| Plants | 64 | 36 | 36 |
| Fungi | 34 | 21 | 21 |

With so few photos per group, most of these differences may be due to chance.

</details>

These figures replace those of 0.7.0, distorted by a fault of the location check (fixed in 0.7.2). Same photos, same settings.

More about BioCLIP 2.5 Huge:

- Its published list lacks almost all reptiles and bony fish. Taxonero adds 70,872 names, downloaded from
  [adn-dan/taxonero-species](https://huggingface.co/datasets/adn-dan/taxonero-species). 18,510 of them, left out by its
  authors, were hardly tested.
- It has its own thresholds: a species is proposed from 0.65 (instead of 0.5) and confirmed from 0.97 (instead of 0.85).
- If the container runs out of memory while loading it, the next start goes back to BioCLIP 2.
- The model you leave stays on the disk. To free the space, stop Taxonero and delete its folder in `data/hf/hub`
  (`models--imageomics--bioclip-2` or `models--imageomics--bioclip-2.5-vith14`).

## Models and data

| Use | Source | License |
|---|---|---|
| Animal detection | [MegaDetector v6](https://github.com/microsoft/Pytorch-Wildlife) (`MDV6-apa-rtdetr-e`) | Apache 2.0; weights CC BY 4.0 |
| Plant, fungus and insect detection | [OWLv2](https://huggingface.co/google/owlv2-base-patch16-ensemble) | Apache 2.0 |
| Identification | [BioCLIP 2](https://huggingface.co/imageomics/bioclip-2), [BioCLIP 2.5 Huge](https://huggingface.co/imageomics/bioclip-2.5-vith14) | MIT |
| Lists of names | TreeOfLife-200M; [taxonero-species](https://huggingface.co/datasets/adn-dan/taxonero-species) | CC0; CC BY 4.0 |
| Names, observations, range maps, status | [GBIF](https://www.gbif.org) | CC0, CC BY |
| Common names, figures | Wikidata | CC0 |
| Articles | Wikipedia, Wikispecies | CC BY-SA |
| Recordings | Wikimedia Commons | per file |
| Reference photos, sex and life stage | [iNaturalist](https://www.inaturalist.org) | per photo, author shown |

Range maps show where people reported the species, not its official range.
