# Safety and known limitations

[Back to the README](../../README.md)

## Safety

- **Immich through its public API only**: no access to its database, files or containers.
- **Cannot delete a photo**: the API key has neither `asset.delete` nor `asset.upload`. A missing permission makes the tool
  read-only, an extra one is reported.
- **Nothing written by default** (`DRY_RUN=true`).
- **Your tags and text stay yours**: the tool only removes what it wrote, and only edits its own `⟦nature⟧` block in the
  description.
- **Everything can be undone**: **Settings > Photo source > Undo what was written to Immich**, or
  `taxonero uninstall --apply`.
- **An Immich update breaks nothing**: if its API changed in a way that matters, the tool goes read-only.
- **The API key** never goes back to the browser and is left out of the backups.
- **Dashboard** protected by a password that is not encrypted on the way: outside a trusted network, use a TLS proxy and set
  `FORWARDED_ALLOW_IPS`.

## Identification

- Models know best the species that are photographed the most. Spiders, fish and fungi are their weak points.
- Animals are found better than plants and insects, whose category is sometimes wrong (an alga taken for a lichen).
- A video is analyzed on a single frame: an animal that shows up later is missed.
- About half of the dogs are not recognized as domestic. A species that can be confused with a domestic one (wolf, wildcat,
  wild boar…) is never confirmed automatically.
- RAW and HEIC files are identified on their preview.
- If GBIF is down, what you identify by hand is not checked against the location. Re-analyze the photo later.

## Immich

- Boxes are only visible in Taxonero: Immich has no extensions.
- Immich 3.3.5 can lose one of two changes made at the same time on a photo. The tool spaces its writes, checks them, and
  leaves alone for 10 minutes a photo you just edited.
- A tag removed by hand in Immich is put back by the daily check. Reject the detection in Taxonero instead.

## Other

- The base map comes from OpenStreetMap, over the Internet.
- **Settings > Log** keeps the last 2000 warnings and errors. The full log is in `docker logs`.
- RAW photos taken with the camera turned were sometimes analyzed lying down up to 0.5.6. The boxes were turned by the update, but
  a wrong species has to be re-analyzed: the photos are listed in **Settings > Log**.
