# Development

[Back to the README](../../README.md)

```sh
python -m venv .venv && .venv/bin/pip install -e '.[cpu,dev]'
.venv/bin/playwright install firefox chromium
.venv/bin/pytest          # needs ExifTool; neither Immich, nor the models, nor the network
.venv/bin/ruff check
npx eslint@9.39.5
```

## With a throwaway Immich

```sh
docker compose -f dev/docker-compose.yml up -d   # 127.0.0.1:2284
./dev/bootstrap.sh                               # admin and restricted key, in dev/.env.dev
.venv/bin/python dev/fetch_dataset.py            # iNaturalist photos with their species
./dev/upload.sh
TAXONERO_TEST_DEV=1 .venv/bin/pytest
```

Before supporting a new version of Immich, start this one with `IMMICH_VERSION=vX.Y.Z`, run the tests, then add the version to
`TESTED_VERSIONS` in `immich/contract.py`.

## Interface

`static/index.html`, `static/app.css` and plain scripts in `static/js/`, loaded in order, without a build step: `core.js` first, one
file per page, then `main.js`. `tests/test_ui.py` opens every page in Firefox and Chromium, on desktop and phone sizes.

## Measurements

| Script | Measures |
|---|---|
| `dev/evaluate_models.py` | both identification models in the whole application |
| `dev/benchmark_e2e.py` | the whole application on `dev/photos` |
| `dev/benchmark_traits.py` | sex and life stage |
| `dev/compare_devices.py` | same results on the GPU and the CPU |
| `dev/screenshots.py` | makes the screenshots of the README |

## Desktop launcher

From the source: `pip install '.[desktop,cpu]'`, then `taxonero desktop`. To build it:
`python packaging/prepare.py && pyinstaller packaging/taxonero.spec`. The packages are made by `.github/workflows/desktop.yml`.
