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
| Exact species | 416 (73.1 %) | 429 (75.4 %) |
| Exact species, without checking the location | 334 (58.7 %) | 390 (68.5 %) |
| Species proposed | 560, 109 wrong (19.5 %) | 521, 62 wrong (11.9 %) |
| Confirmed automatically | 273, 19 wrong (7.0 %) | 271, 15 wrong (5.5 %) |

569 recent iNaturalist photos of 10 groups, whole application (`dev/evaluate_models.py`). They also served to choose the
thresholds of BioCLIP 2.5, which may favour it a little. Its lead of 2.3 points may be due to chance (95 % interval: -0.9 to +5.5),
but it clearly proposes fewer wrong species.

**Take BioCLIP 2** unless you have memory to spare. For BioCLIP 2.5 Huge on a CPU, set `MEM_LIMIT=10g`: with 7 GB, a photo takes
four times longer. It has not been tried on a GPU yet, so the 12 GB advised are provisional.

<details>
<summary>Exact species per group</summary>

| Group | Photos | BioCLIP 2 | BioCLIP 2.5 Huge |
|---|---|---|---|
| Birds | 65 | 52 | 54 |
| Mammals | 40 | 33 | 32 |
| Lizards and snakes | 83 | 61 | 62 |
| Turtles | 32 | 27 | 27 |
| Amphibians | 58 | 48 | 47 |
| Bony fish | 83 | 50 | 54 |
| Insects | 79 | 68 | 66 |
| Arachnids | 30 | 26 | 24 |
| Plants | 64 | 37 | 44 |
| Fungi | 35 | 14 | 19 |

With so few photos per group, most of these differences may be due to chance.

</details>

The figures published with 0.7.0 are withdrawn: the location check was wrong (fixed in 0.7.2).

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
