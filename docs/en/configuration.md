# Configuration

[Back to the README](../../README.md)

Most settings are on the **Settings** page and take precedence over the environment. `DRY_RUN` and the password stay in the
environment. Every variable is explained in [`.env.example`](../../.env.example).

## Photo sources

**Immich** by default. With `SOURCE=local`, a folder mounted at `/photos` (`PHOTOS_DIR`), writable by the container user:

```yaml
    volumes:
      - ./data:/data
      - /path/to/my/photos:/photos
```

Results go to an XMP file next to each photo (hierarchical keywords and description), read by digiKam, darktable, Adobe
Bridge, Immich, and Lightroom Classic for RAW files. Formats: JPEG, PNG, WebP, TIFF, HEIC and RAW. No videos, and photos of
people are not recognized.

The **desktop edition** can also read the library of a photo application, without ever changing it:

| Application | To set in it |
|---|---|
| darktable | Preferences > storage: "look for updated XMP files on startup" |
| Lightroom Classic | "Automatically write changes into XMP", then Metadata > "Read Metadata from Files". Closed during the reading |
| RawTherapee | Preferences > Metadata: "XMP sidecar synchronization" set to "read" |
| RapidRAW | XMP sync on |
| Apple Photos | Open this library in Photos, and allow Taxonero to control it |

What to know:

- **Lightroom** only reads the keywords of RAW files this way, not of JPEG, TIFF, HEIC or DNG. Tested on a rebuilt catalog, not
  with Lightroom itself.
- **RapidRAW** never removes a keyword read from an XMP file. Not tested with RapidRAW itself.
- **darktable** writes its XMP files again when you edit a photo: accept the reload at startup first.
- **Apple Photos** has no hierarchical keywords, and no XMP file: Photos writes the keywords itself. Not tested on a Mac.

**Several sources** at once: **Settings > Photo source > Other sources**. Each keeps its photos and gets its own results.
Removing one hides its photos and reviews, which come back if you add it again.

## Main options

| Variable | Default | Effect |
|---|---|---|
| `DRY_RUN` | `true` | writes nothing to Immich nor to XMP files |
| `CLASSIFIER_MODEL` | `bioclip-2` | or `bioclip-2.5-huge` ([which one?](models.md#which-model)) |
| `DEVICE` | `auto` | `cpu`, `cuda`, `xpu` or `mps` |
| `ANALYSIS_WINDOW` | | hours of analysis, for example `01:00-07:00` |
| `AUTO_CONFIRM` | `rule` | `calibrated`, `fixed` or `off` (see below) |
| `DETECTION` | `auto` | `manual`: you draw the boxes, only they are identified |
| `DETECT_GROUPS` | `animal,plant,fungus` | groups to look for |
| `SKIP_PEOPLE` | `true` | skips photos where Immich recognized someone |
| `SKIP_RAW_TWINS` | `true` | the RAW of a JPEG gets its tags without being analyzed |
| `ANALYZE_VIDEOS` | `true` | analyzes the key frame of videos |
| `EXCLUDE_EXTINCT` | `true` | drops species known mostly from fossils |
| `HIDE_ABSENT` | `false` | drops species never seen in the area |
| `FULL_IMAGE_FALLBACK` | `false` | identifies the whole photo when no subject is found |
| `GBIF_LOCAL` | `true` | local copy of the GBIF names (~1.5 GB), twice as fast |
| `NAMES_LANG` | interface | language of the tags and descriptions |
| `BACKUP_KEEP` | `7` | daily backups kept |
| `PUID`, `PGID` | `1000` | user of the container, owner of `./data` |

### Automatic confirmation

With `rule`, a detection is confirmed when its confidence is at least 0.85 (0.97 with BioCLIP 2.5 Huge), the species is seen nearby and no
other candidate exceeds 5 %. After 100 reviews, the threshold measured on your own reviews replaces it if it is stricter.
Spiders and fish are never confirmed automatically, until 10 reviews of a group show that the model is reliable on it.

5 % of these cases are left to review on purpose (`AUTO_CONFIRM_AUDIT`, "Audit" filter), to measure the errors.

## Command line

With Docker: `docker exec taxonero taxonero …`

```
taxonero check                 compatibility with the Immich server
taxonero scan                  new or changed photos
taxonero analyze [--limit N]   detection and identification
taxonero sync [--apply]        write the results (dry run without --apply)
taxonero uninstall [--apply]   remove from Immich everything the tool wrote
taxonero calibrate             confirmation threshold measured on your reviews
taxonero reanalyze SCOPE       queue again: failed, outdated (other model), all, or located
taxonero serve                 dashboard and automatic loop (default)
```

`reanalyze` never touches what you reviewed. `located` takes the photos that have a location, and is the only one to take back
the automatic confirmations.

## Backup

Your reviews are only in `data/taxonero.sqlite`. A copy is made every day in `data/backups/`, without the Immich key: include
this folder in your own backups.

To restore: stop the container, copy a backup over `data/taxonero.sqlite`, start again, and enter the API key.
