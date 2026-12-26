"""Test photos no model has been trained on: iNaturalist observations published after 1 March 2026 (BioCLIP 2.5 came
out in February), "research grade", CC0 or CC-BY, in several regions of the world.

One photo per observation, at most two per observer and species and four per species. Two halves without a common
observer: "tune" for every choice and threshold, "final" looked at only once, for the published figures.
Output: dev/photos_recent/*.jpg + truth.csv
"""

import collections
import csv
import hashlib
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

OUT = Path(__file__).parent / "photos_recent"
SINCE = "2026-03-01"
# iNaturalist places; "" is the whole world.
REGIONS = {"France": 6753, "Australia": 6744, "Europe": 97391, "North America": 97394, "Africa": 97392, "Asia": 97395,
           "South America": 97389, "World": ""}
# group: (iNaturalist taxa, number of photos)
GROUPS = {"Birds": ("3", 130), "Mammals": ("40151", 80), "Lizards and snakes": ("26172", 170), "Turtles": ("39532", 64),
          "Amphibians": ("20978", 120), "Bony fish": ("47178", 170), "Insects": ("47158", 160), "Arachnids": ("47119", 60),
          "Plants": ("47126", 130), "Fungi": ("47170", 70)}


def get(http: httpx.Client, url: str, **kw) -> httpx.Response:
    for wait in (5, 20, 60, None):
        try:
            r = http.get(url, **kw)
            if r.status_code == 200:
                return r
            if r.status_code not in (429, 500, 502, 503, 504) or wait is None:
                r.raise_for_status()
        except httpx.TransportError:
            if wait is None:
                raise
        time.sleep(wait)
    raise RuntimeError(url)


def observations(http: httpx.Client, taxon: str, wanted: int) -> list[dict]:
    rows, species, pairs, seen = [], collections.Counter(), collections.Counter(), set()
    for turn in range(6):
        for n, (region, place) in enumerate(REGIONS.items()):
            goal = round(wanted * (n + 1) / len(REGIONS)) if turn == 0 else wanted
            if len(rows) >= goal:
                continue
            params = {"quality_grade": "research", "taxon_id": taxon, "photo_license": "cc0,cc-by", "rank": "species",
                      "created_d1": SINCE, "geoprivacy": "open", "order_by": "random", "per_page": 100}
            r = get(http, "https://api.inaturalist.org/v1/observations", params=params | ({"place_id": place} if place else {}))
            time.sleep(1.1)   # one request per second at most, asked by iNaturalist
            for obs in r.json()["results"]:
                t, user = obs["taxon"], obs["user"]["id"]
                photo = next((p for p in obs["photos"] if p.get("license_code") in ("cc0", "cc-by")), None)
                if len(rows) >= goal or not photo or not obs.get("location") or not obs.get("observed_on") or obs["id"] in seen:
                    continue
                if species[t["id"]] >= 4 or pairs[user, t["id"]] >= 2:
                    continue
                seen.add(obs["id"]); species[t["id"]] += 1; pairs[user, t["id"]] += 1
                lat, lon = obs["location"].split(",")
                rows.append({"file": f"inat_{obs['id']}.jpg", "region": region, "taxon_id": t["id"], "name": t["name"],
                             "common": t.get("preferred_common_name", ""), "lat": lat, "lon": lon, "date": obs["observed_on"],
                             "created": obs["created_at"][:10], "observer": user, "license": photo["license_code"],
                             "attribution": photo.get("attribution", ""), "url": photo["url"].replace("/square.", "/large."),
                             "source": f"https://www.inaturalist.org/observations/{obs['id']}"})
        if len(rows) >= wanted:
            break
    return rows


def halves(rows: list[dict]) -> None:
    """Every observer in one half only, each group shared as evenly as possible."""
    by_user = collections.defaultdict(list)
    for r in rows:
        by_user[r["observer"]].append(r)
    count = collections.Counter()
    for user in sorted(by_user, key=lambda u: (-len(by_user[u]), hashlib.sha256(str(u).encode()).hexdigest())):
        gap = sum(count[r["group"], "tune"] - count[r["group"], "final"] for r in by_user[user])
        half = "final" if gap > 0 else "tune"
        for r in by_user[user]:
            r["half"] = half
            count[r["group"], half] += 1


def main() -> None:
    OUT.mkdir(exist_ok=True)
    rows = []
    with httpx.Client(timeout=60, headers={"User-Agent": "species-benchmark/0.1"}) as http:
        for group, (taxon, wanted) in GROUPS.items():
            found = observations(http, taxon, wanted)
            rows += [{"group": group, **r} for r in found]
            print(f"{group}: {len(found)}/{wanted}, {len({r['name'] for r in found})} species", flush=True)

        def load(r: dict) -> bool:
            path = OUT / r["file"]
            if not path.exists():
                content = get(http, r["url"]).content
                if not content.startswith(b"\xff\xd8"):
                    return False
                path.write_bytes(content)
            return True
        with ThreadPoolExecutor(4) as pool:
            ok = list(pool.map(load, rows))
    rows = [r for r, good in zip(rows, ok) if good]
    halves(rows)
    with open(OUT / "truth.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print(f"{len(rows)} photos in {OUT}", collections.Counter((r["group"], r["half"]) for r in rows))


if __name__ == "__main__":
    if (OUT / "truth.csv").exists():
        sys.exit(f"{OUT / 'truth.csv'} exists: the photos are drawn at random, delete it to draw others")
    main()
