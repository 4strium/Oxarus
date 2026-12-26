# Oxarus — repères pour contribuer

## But
Oxarus est un serveur Python local pour Nuvio : il résout les métadonnées TMDB, capture un flux vidéo et expose un manifeste, un fournisseur Nuvio et les flux (HLS par défaut ou fichier téléchargé).

## Structure et fichiers clés
- `server.py` : application FastAPI, routes HTTP, tâches de capture/téléchargement, proxy HLS et service de fichiers.
- `configuration.py` : chargement de `config.json`, valeurs par défaut et surcharge des secrets par environnement.
- `downloader.py` : capture de flux avec Playwright/Chromium et traitement FFmpeg pour le mode téléchargement.
- `metadata.py` : appels TMDB et résolution des identifiants/titres.
- `config.json` : paramètres du serveur et du fournisseur (port par défaut `9500`, mode HLS par défaut).
- `provider/localserver.template.js` : modèle du plugin Nuvio historique (polling) ; `server.py` remplace ses marqueurs à la requête.
- `provider/provider.template.js` : modèle du plugin Nuvio par fournisseur ; `server.py` le rend à `/providers/{provider_id}.js` avec les marqueurs `__BASE_URL__`, `__API_KEY__`, `__PROVIDER_ID__`, `__PROVIDER_NAME__`, `__AVAILABILITY_ENDPOINT__`. Le manifeste `/plugin/manifest.json` liste un scraper par fournisseur activé ; `GET /api/providers/{provider_id}/availability` sonde uniquement ce fournisseur (capture HLS seule, mise en cache) et renvoie des flux `/play/{mode}/{provider}/{token}` en attente de sélection.
- `requirements.txt` : dépendances Python, dont FastAPI, Uvicorn, HTTPX, Playwright et Ruff.
- `downloads/` et `library.json` : données locales de téléchargement/index ; ignorées par Git.
- `providers/` : un module par fournisseur (`atlantic`, `vsembed`) autour de `downloader.extract_video_stream(..., stream_only=True)`.
- `tests/` : tests unitaires `unittest` (capture navigateur et TMDB simulées).


## Installer, lancer, vérifier
Python 3.10 ou ultérieur est demandé dans le README.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
playwright install chromium
export TMDB_API_KEY="votre-cle"
python server.py
```
Le serveur affiche l’URL du manifeste (`/manifest.json`) ; `/health` sert de contrôle de disponibilité. Pour le mode téléchargement, FFmpeg doit aussi être installé et accessible.

- Tests : `python -m unittest discover -s tests -v` (20 tests, sans Chromium ni clé réelle). Lint : `ruff check server.py configuration.py addon.py tests/ providers/`.
- Build : aucune étape ou commande de build/package configurée ; le serveur se lance directement avec Python.
- Ruff figure dans `requirements.txt`, mais aucune configuration ni commande de lint n’a été trouvée.

## Conventions observées et contraintes
- Python : fonctions/variables en `snake_case`, constantes en `UPPER_SNAKE_CASE`, annotations de types et fonctions `async` pour les opérations réseau/serveur.
- Le modèle JavaScript utilise des chaînes de promesses : il indique éviter `async/await` pour compatibilité Hermes.
- Garder la configuration centralisée dans `config.json` et `configuration.py` ; `NUVIO_CONFIG` peut remplacer le chemin de config.
- Ne pas mettre de clé TMDB dans la config ou Git : utiliser `TMDB_API_KEY`. La clé serveur peut venir de `OXARUS_API_KEY` ; ne pas committer de secrets.
- Ne pas retirer/renommer les marqueurs `__BASE_URL__`, `__API_KEY__`, `__STREAMS_ENDPOINT__`, `__MAX_WAIT_MS__`, `__POLL_SECONDS__` sans adapter leur remplacement dans `server.py`.
- Playwright requiert Chromium installé ; le mode téléchargement appelle `ffmpeg`.
- Ne pas committer les téléchargements ni `library.json` (déjà exclus dans `.gitignore`).

## Incertitudes
Aucun workflow CI, système de packaging ou test automatisé n’a été observé dans les fichiers de configuration consultés. Les commandes de test/build n’ont donc pas pu être vérifiées.