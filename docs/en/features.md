# Features

[Back to the README](../../README.md)

## Analysis

- Finds the subjects (boxes), identifies the species, and compares it with the observations made around the place.
- Videos are analyzed on the key frame chosen by Immich.
- Confirms automatically when the confidence is high, the species is seen nearby and no other candidate is credible.
  Never in a group where the model is often wrong (spiders and fish at first, then according to your reviews).
- Skips domestic animals by default (dogs, cats, horses, cattle, chickens).
- Can be paused at any time, which frees the processor and the memory.

## Review

- Full-screen viewer driven by the keyboard, with undo (`U`) for the whole session, zoom, and boxes you can draw.
- For each candidate: its range on a mini map, whether it lives in the region, and why it was not confirmed automatically.
- **Compare with photos**: your subject next to reference photos from iNaturalist. `1`-`5` candidate, `←` `→` photo,
  `⏎` choose.
- **Bulk actions** on a selection, a month or a whole filter: confirm, reject, set a species or a location, back to
  review, re-analyse, delete, export to CSV.
- **Location set by hand** for photos without GPS. The candidates are ranked again at once. A real GPS position is never
  replaced.
- **Bursts**: photos of the same camera less than 2 min and 1 km apart are stacked. A species suggested on at least 4 of
  them corrects an isolated one, if it was already a credible candidate. The viewer says so.

## Your collection

- **A page per species**: your photos, names, classification, range map with your observations, Wikipedia or Wikispecies
  article. Also a page for each genus, family, order, class…
- **At a glance**: season in the region, frequency nearby, native or introduced, a few figures, a recording.
- **Grid or tree** of your species, with filters by group and IUCN Red List status.
- **Statistics**: accumulation curve, seasons, map, countries, Red List, gear.
- **Search** by common name in any language, scientific name or synonym.

<p><img src="../screenshots/en/photos.jpg" width="49%" alt="Photos, filtered by status and group"> <img src="../screenshots/en/stats.jpg" width="49%" alt="Statistics"></p>

## Options

- **Sex** and **life stage** of the animals (off by default, **Settings > Analysis**). A small model per species is learnt
  from annotated iNaturalist photos, and used only if it is right at least 90 % of the time on photos left aside. Nothing
  is suggested where the difference does not show. You can always set them by hand. They stay in Taxonero.
- **Identify**: drop an image to identify it without storing it.
- **Public identification page** (off by default, **Settings > General** or `PUBLIC_IDENTIFY=true`): `/identify` opens
  without a password. It shows nothing else of your library and keeps no image. Limits: 25 MB per image, 20 images per
  address every 10 minutes, 3 at once. It uses your server's GPU or CPU. Behind a proxy, set `FORWARDED_ALLOW_IPS`.

## What is written

Only for confirmed detections, and only with `DRY_RUN=false`:

- in Immich, hierarchical tags (`Nature/Aves/Passeriformes/Paridae/Parus/Great Tit (Parus major)`) and a block in the
  description, with the name and a Wikipedia link;
- otherwise, an XMP file next to the photo ([details](configuration.md#photo-sources)).

Names follow the language of the interface, a fixed one, or stay scientific (**Settings > General**).
