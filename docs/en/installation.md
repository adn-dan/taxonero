# Installation

[Back to the README](../../README.md)

You need Immich v3 (tested on 3.3.5) or a folder of photos, and Docker or the desktop edition.

## Docker

1. Get the repository, then run `./detect-gpu.sh`. It creates `.env` and writes the detected hardware (`GPU=`).
   Set `DASHBOARD_PASSWORD` and `TZ`.
2. `docker compose up -d`
3. Open `http://<server>:8765` (user `nature`) and enter in **Settings > Photo source > Immich**:
   - the address of Immich as seen from the container, for example `http://192.168.1.10:2283`;
   - an API key, created in Immich under **Account Settings > API Keys**, with only `asset.read`, `asset.update`,
     `asset.view`, `server.about`, `tag.asset`, `tag.create`, `tag.delete` and `tag.read`. The list can be copied from the
     page. Optional: `asset.download`, to identify small subjects and zoom on the original.

   **Test** tells you what is wrong. The tool only sees the photos of the account that created the key.
4. Check the GPU in **Settings > AI models**, and review a few dozen detections.
5. When you are happy with the results, set `DRY_RUN=false` and run `docker compose up -d` again.

**Update**: `docker compose pull && docker compose up -d`. `VERSION=0.7.2` in `.env` pins a version.

**Build it yourself**: `docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build`.

**Portainer, Unraid, Synology**: a stack with `docker-compose.yml`, `hwaccel.yml` and the variables of `.env.example`.
**Podman**: `podman compose`; for an NVIDIA card, `devices: [nvidia.com/gpu=all]` replaces the `deploy` block of `hwaccel.yml`.

## TrueNAS SCALE

1. For an NVIDIA card: **Apps > Configuration > Settings**, tick *Install NVIDIA Drivers*.
2. In **System > Shell**, create the data folder:
   `sudo mkdir -p /mnt/POOL/apps/taxonero/data && sudo chown 568:568 /mnt/POOL/apps/taxonero/data`
3. **Apps > Discover Apps > ⋮ > Install via YAML**: paste [`taxonero.yaml`](../../deploy/truenas/taxonero.yaml) after setting
   the image, the pool and the password. Image: `latest-cuda13` for a driver from 580 (`nvidia-smi`), `latest-cuda12`
   before, `latest-cpu` without a card (then remove the `deploy` block).
4. Open `http://<nas>:8765` and connect Immich as above, with the address of the NAS and the port of the Immich app
   (30041 by default).

**Update**: **Apps > taxonero > Edit**, then *Save* without changing anything.

**Logo and version on the app card** (optional, after the installation and each update, then **Edit** > *Save*):

```sh
curl -fsSL https://raw.githubusercontent.com/adn-dan/taxonero/main/deploy/truenas/app-info.sh | sudo sh
```

To build the image on the NAS, see [`build.sh`](../../deploy/truenas/build.sh).

## Desktop edition

The same program on your computer, without Docker. Download it from the
[Releases](https://github.com/adn-dan/taxonero/releases):

| System | File |
|---|---|
| Windows (x64, ARM) | `…-setup.exe`, or `…-portable.zip` without installation |
| macOS (Apple Silicon) | `….dmg` |
| Debian 12, Ubuntu 22.04, Mint, or later | `….deb` |
| Fedora, openSUSE | `….rpm` |
| Other Linux, glibc 2.35 or later | `….AppImage`, made executable with `chmod +x` |

The first launch installs PyTorch for your graphics card (2 to 5 GB), then downloads the models (about 5 GB). It needs an
Internet connection.

- The applications are not signed. Windows: **More info > Run anyway**. macOS: **System Settings > Privacy & Security >
  Open Anyway**.
- The dashboard only answers to the application's own window. No account nor password.
- Data: `%LOCALAPPDATA%\taxonero` (Windows), `~/Library/Application Support/taxonero` (macOS),
  `~/.local/share/taxonero` (Linux). Uninstalling leaves it there.
- `taxonero --reinstall` starts the installation again (new card, repair).
  `TAXONERO_GPU=cpu|cu130|cu128|rocm|xpu|mps|amd-win` forces a variant.

## Graphics cards

| Card | `GPU=` (Docker) | Image | To install |
|---|---|---|---|
| NVIDIA, driver ≥ 580 | `cuda13` | ~7 GB | Docker: NVIDIA Container Toolkit |
| NVIDIA, driver ≥ 525 | `cuda12` | ~7 GB | same |
| AMD | `rocm` | over 15 GB | Linux: `amdgpu` driver, user in the `render` and `video` groups. Windows (desktop): Radeon RX 7000 or 9000, driver 26.1.1 or later |
| Intel Arc, Core Ultra | `xpu` | ~8 GB | Linux desktop: Intel's compute driver (`intel-compute-runtime`, or `intel-opencl-icd libze-intel-gpu1` on Ubuntu) |
| Apple Silicon | desktop only | | nothing |
| None, or Intel Iris Xe and UHD | `cpu` | ~2 GB | nothing |

A small test runs at startup: if the card does not work, the analysis runs on the CPU and **Settings > AI models** says
why. Models leave the GPU after 5 minutes without work (`MODELS_IDLE_MINUTES`). `MEM_LIMIT` caps the memory of the container
(8 GB by default). Intel Macs are not supported.

On a CPU or a slow graphics chip, the plant and insect detector only runs when no animal is found, which is two to three times
faster. Change it in **Settings > Analysis > Compute**.

**AMD graphics built into the processor**: AMD's library does not support most of them, and the analysis runs on the CPU. Present
the chip as a close one in `.env`, then `docker compose up -d`: `HSA_OVERRIDE_GFX_VERSION=11.0.0` for gfx1103 (Radeon 740M, 780M),
`10.3.0` for gfx1031 to gfx1036 (Radeon 680M). AMD does not officially support this. These small chips are not always faster
than the CPU (Radeon 740M: 3.5 s per photo, 3.6 s on its CPU): compare, and set `DEVICE=cpu` if it does better.

## Test status

| Install | Hardware | Status |
|---|---|---|
| Docker, Linux x86 | CPU | tested |
| Docker, Linux x86 | NVIDIA, `cuda13` | in use on TrueNAS SCALE with an RTX 3060 |
| Docker, Linux x86 | NVIDIA `cuda12`, Intel `xpu` | untested |
| Docker, Linux x86 | AMD, `rocm` | reported working by a user on a Radeon 740M (Ryzen 5 8500G), with `HSA_OVERRIDE_GFX_VERSION=11.0.0`; other cards untested |
| Docker, Linux ARM | CPU | untested |
| Docker Desktop, macOS or Windows | CPU | untested |
| Desktop, Linux x86 | CPU | tested |
| Desktop, Windows 11 | NVIDIA (RTX 4070) | tested |
| Desktop, macOS | Mac M4 | reported working by a user |
| Desktop, other systems and cards | | untested |

Did it work on yours, or not? [Tell me](https://github.com/adn-dan/taxonero/issues), with what **Settings > AI models** shows.
