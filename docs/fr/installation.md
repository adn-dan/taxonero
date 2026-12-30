# Installation

[Retour au README](../../README.fr.md)

Il te faut Immich v3 (testé sur 3.3.5) ou un dossier de photos, et Docker ou l'édition de bureau.

## Docker

1. Récupère le dépôt, puis lance `./detect-gpu.sh`. Il crée `.env` et y note le matériel détecté (`GPU=`).
   Règle `DASHBOARD_PASSWORD` et `TZ`.
2. `docker compose up -d`
3. Ouvre `http://<serveur>:8765` (utilisateur `nature`) et indique dans **Paramètres > Source des photos > Immich** :
   - l'adresse d'Immich vue depuis le conteneur, par exemple `http://192.168.1.10:2283` ;
   - une clé API, créée dans Immich (**Paramètres du compte > Clés API**), avec seulement `asset.read`, `asset.update`,
     `asset.view`, `server.about`, `tag.asset`, `tag.create`, `tag.delete` et `tag.read`. La liste se copie depuis la page.
     En option : `asset.download`, pour identifier les petits sujets et zoomer sur l'original.

   **Tester** dit ce qui ne va pas. L'outil ne voit que les photos du compte qui a créé la clé.
4. Vérifie la carte graphique dans **Paramètres > Modèles d'IA**, et relis quelques dizaines de détections.
5. Quand les résultats te conviennent, mets `DRY_RUN=false` et relance `docker compose up -d`.

**Mise à jour** : `docker compose pull && docker compose up -d`. `VERSION=0.7.2` dans `.env` fixe une version.

**La construire soi-même** : `docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build`.

**Portainer, Unraid, Synology** : une stack avec `docker-compose.yml`, `hwaccel.yml` et les variables de `.env.example`.
**Podman** : `podman compose` ; pour une carte NVIDIA, `devices: [nvidia.com/gpu=all]` remplace le bloc `deploy` de `hwaccel.yml`.

## TrueNAS SCALE

1. Pour une carte NVIDIA : **Apps > Configuration > Settings**, coche *Install NVIDIA Drivers*.
2. Dans **System > Shell**, crée le dossier de données :
   `sudo mkdir -p /mnt/POOL/apps/taxonero/data && sudo chown 568:568 /mnt/POOL/apps/taxonero/data`
3. **Apps > Discover Apps > ⋮ > Install via YAML** : colle [`taxonero.yaml`](../../deploy/truenas/taxonero.yaml) après avoir réglé
   l'image, le pool et le mot de passe. Image : `latest-cuda13` avec un pilote à partir de 580 (`nvidia-smi`), `latest-cuda12`
   avant, `latest-cpu` sans carte (retire alors le bloc `deploy`).
4. Ouvre `http://<nas>:8765` et connecte Immich comme ci-dessus, avec l'adresse du NAS et le port de l'app Immich (30041 par
   défaut).

**Mise à jour** : **Apps > taxonero > Edit**, puis *Save* sans rien changer.

**Logo et version sur la carte de l'app** (facultatif, après l'installation et chaque mise à jour, puis **Edit** > *Save*) :

```sh
curl -fsSL https://raw.githubusercontent.com/adn-dan/taxonero/main/deploy/truenas/app-info.sh | sudo sh
```

Pour construire l'image sur le NAS, voir [`build.sh`](../../deploy/truenas/build.sh).

## Édition de bureau

Le même programme sur ton ordinateur, sans Docker. Télécharge-le dans les
[Releases](https://github.com/adn-dan/taxonero/releases) :

| Système | Fichier |
|---|---|
| Windows (x64, ARM) | `…-setup.exe`, ou `…-portable.zip` sans installation |
| macOS (Apple Silicon) | `….dmg` |
| Debian 12, Ubuntu 22.04, Mint, ou plus récent | `….deb` |
| Fedora, openSUSE | `….rpm` |
| Autre Linux, glibc 2.35 ou plus récente | `….AppImage`, rendue exécutable avec `chmod +x` |

Le premier lancement installe PyTorch pour ta carte graphique (2 à 5 Go), puis télécharge les modèles (environ 5 Go). Il faut une
connexion à Internet.

- Les applications ne sont pas signées. Windows : **Informations complémentaires > Exécuter quand même**. macOS :
  **Réglages Système > Confidentialité et sécurité > Ouvrir quand même**.
- Le dashboard ne répond qu'à la fenêtre de l'application. Ni compte ni mot de passe.
- Données : `%LOCALAPPDATA%\taxonero` (Windows), `~/Library/Application Support/taxonero` (macOS),
  `~/.local/share/taxonero` (Linux). La désinstallation les laisse en place.
- `taxonero --reinstall` recommence l'installation (nouvelle carte, réparation).
  `TAXONERO_GPU=cpu|cu130|cu128|rocm|xpu|mps|amd-win` impose une variante.

## Cartes graphiques

| Carte | `GPU=` (Docker) | Image | À installer |
|---|---|---|---|
| NVIDIA, pilote ≥ 580 | `cuda13` | ~7 Go | Docker : NVIDIA Container Toolkit |
| NVIDIA, pilote ≥ 525 | `cuda12` | ~7 Go | idem |
| AMD | `rocm` | plus de 15 Go | Linux : pilote `amdgpu`, utilisateur dans les groupes `render` et `video`. Windows (bureau) : Radeon RX 7000 ou 9000, pilote 26.1.1 ou plus récent |
| Intel Arc, Core Ultra | `xpu` | ~8 Go | bureau Linux : pilote de calcul d'Intel (`intel-compute-runtime`, ou `intel-opencl-icd libze-intel-gpu1` sous Ubuntu) |
| Apple Silicon | bureau seulement | | rien |
| Aucune, ou Intel Iris Xe et UHD | `cpu` | ~2 Go | rien |

Un petit test est fait au démarrage : si la carte ne marche pas, l'analyse se fait sur le processeur et **Paramètres > Modèles d'IA**
dit pourquoi. Les modèles quittent la carte après 5 minutes sans travail (`MODELS_IDLE_MINUTES`). `MEM_LIMIT` plafonne la
mémoire du conteneur (8 Go par défaut). Les Mac Intel ne sont pas pris en charge.

Sur processeur ou sur une puce graphique lente, le détecteur de plantes et d'insectes ne passe que si aucun animal n'est trouvé,
ce qui est deux à trois fois plus rapide. Ça se change dans **Paramètres > Analyse > Calcul**.

**Puce graphique AMD intégrée au processeur** : la bibliothèque d'AMD n'en prend pas la plupart en charge, et l'analyse se fait sur
le processeur. Fais passer la puce pour un modèle proche dans `.env`, puis `docker compose up -d` : `HSA_OVERRIDE_GFX_VERSION=11.0.0`
pour gfx1103 (Radeon 740M, 780M), `10.3.0` pour gfx1031 à gfx1036 (Radeon 680M). AMD ne le prend pas officiellement en charge. Ces
petites puces ne sont pas toujours plus rapides que le processeur (Radeon 740M : 3,5 s par photo, 3,6 s sur son processeur) :
compare, et mets `DEVICE=cpu` s'il fait mieux.

## Ce qui a été testé

| Installation | Matériel | État |
|---|---|---|
| Docker, Linux x86 | processeur | testé |
| Docker, Linux x86 | NVIDIA, `cuda13` | utilisé sur TrueNAS SCALE avec une RTX 3060 |
| Docker, Linux x86 | NVIDIA `cuda12`, Intel `xpu` | non testé |
| Docker, Linux x86 | AMD, `rocm` | fonctionne selon un utilisateur sur une Radeon 740M (Ryzen 5 8500G), avec `HSA_OVERRIDE_GFX_VERSION=11.0.0` ; autres cartes non testées |
| Docker, Linux ARM | processeur | non testé |
| Docker Desktop, macOS ou Windows | processeur | non testé |
| Bureau, Linux x86 | processeur | testé |
| Bureau, Windows 11 | NVIDIA (RTX 4070) | testé |
| Bureau, macOS | Mac M4 | fonctionne d'après un utilisateur |
| Bureau, autres systèmes et cartes | | non testé |

Ça marche chez toi, ou pas ? [Dis-le-moi](https://github.com/adn-dan/taxonero/issues), avec ce qu'affiche **Paramètres > Modèles d'IA**.
