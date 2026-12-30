<p align="center"><img src="packaging/icons/taxonero.svg" width="128" alt="Taxonero logo"></p>

# Taxonero

**English** · [Français](README.fr.md)

Finds and names the wildlife in your photos: birds, mammals, reptiles, amphibians, insects, spiders, fish, plants,
fungi and lichens. Everything runs on your own machine, on an [Immich](https://immich.app) library, a folder, or a
photo application (darktable, Lightroom Classic, RawTherapee, RapidRAW, Apple Photos). **Your pictures are never modified.**

<p align="center"><a href="docs/screenshots/en/viewer.jpg"><img src="docs/screenshots/en/viewer.jpg" alt="Viewer: subject and candidates"></a></p>

<table>
<tr>
<td width="50%"><a href="docs/screenshots/en/compare.jpg"><img src="docs/screenshots/en/compare.jpg" alt="Comparison with reference photos"></a></td>
<td width="50%"><a href="docs/screenshots/en/subjects.jpg"><img src="docs/screenshots/en/subjects.jpg" alt="Several subjects in one photo: a koi and a turtle"></a></td>
</tr>
<tr>
<td width="50%"><a href="docs/screenshots/en/species.jpg"><img src="docs/screenshots/en/species.jpg" alt="Your species, by group"></a></td>
<td width="50%"><a href="docs/screenshots/en/species-page.jpg"><img src="docs/screenshots/en/species-page.jpg" alt="Species page: map and article"></a></td>
</tr>
<tr>
<td width="50%"><a href="docs/screenshots/en/tree.jpg"><img src="docs/screenshots/en/tree.jpg" alt="Your species in the tree of life"></a></td>
<td width="50%"><a href="docs/screenshots/en/stats.jpg"><img src="docs/screenshots/en/stats.jpg" alt="Statistics"></a></td>
</tr>
</table>

<sub>Photos in the screenshots: © adn-dan, all rights reserved, except the reference photos from iNaturalist ([credits](docs/screenshots/CREDITS.md)).</sub>

## What it does

- **Identifies** each subject of a photo or video, and checks that the species lives where it was taken.
- **Confirms the safe cases** by itself and leaves the others for you to review, quickly, with the keyboard.
- **Builds your collection**: a page per species with your photos, its range map and its article, a tree of life, statistics.
- **Writes the result back**, only if you ask: tags and description in Immich, or XMP files next to your photos.
- Interface in 12 languages, species names in 15.

[All the features](docs/en/features.md)

## Quick start

With Docker, on Linux:

```sh
git clone https://github.com/adn-dan/taxonero.git && cd taxonero
./detect-gpu.sh          # creates .env and picks the image for your hardware
nano .env                # set DASHBOARD_PASSWORD and TZ
docker compose up -d
```

Open `http://<server>:8765` (user `nature`): the page guides you to connect Immich. The first analysis downloads about
5 GB of models. Nothing is written to Immich until you set `DRY_RUN=false`.

No server? The [desktop edition](docs/en/installation.md#desktop-edition) (Windows, macOS, Linux) needs no Docker.
There is also a [TrueNAS SCALE](docs/en/installation.md#truenas-scale) app file.

A GPU is recommended, not required: count about 6 s per photo on a laptop CPU.

## Documentation

| | |
|---|---|
| [Features](docs/en/features.md) | review, bursts, comparison, sex and life stage, public page |
| [Installation](docs/en/installation.md) | Docker, TrueNAS, desktop, graphics cards, what has been tested |
| [Configuration](docs/en/configuration.md) | photo sources, options, command line, backup |
| [Models and accuracy](docs/en/models.md) | models used, which one to choose, measured results |
| [Safety and known limitations](docs/en/limitations.md) | what the tool can and cannot do to your library |
| [Development](docs/en/development.md) | tests, dev Immich, benchmarks |

## Good to know

- Taxonero talks to Immich through its public API, with a key that cannot delete photos. Everything it writes
  [can be undone](docs/en/limitations.md#safety).
- The AI makes mistakes, more often on spiders, fish and fungi. Do not rely on it to eat a mushroom or handle an animal.
- A personal project, tested with the hardware at hand. [Feedback is welcome](https://github.com/adn-dan/taxonero/issues).
- With BioCLIP 2.5 Huge, the optional model, Taxonero uses its own list of 70,872 additional species names, published on Hugging Face:
  [adn-dan/taxonero-species](https://huggingface.co/datasets/adn-dan/taxonero-species).

**The name**: Taxonero is a contraction of *taxon* and *neuro*. In Spanish, where *-ero* often marks a trade (*panadero*, the baker), it also
sounds like the person who takes care of the taxa.

Inspired by [Specio](https://specio.life). Not affiliated with Immich.

## License

[AGPL-3.0](LICENSE). The models, data and photos keep [their own licenses](docs/en/models.md#models-and-data).
