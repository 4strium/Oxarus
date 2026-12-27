# Oxarus — repères pour contribuer

## But
Oxarus est un serveur Python local pour Nuvio. Il résout les métadonnées TMDB, sonde plusieurs fournisseurs, expose un plugin par fournisseur et sert les flux HLS ou les fichiers téléchargés.

## Architecture et fichiers clés
- `server.py` : routes FastAPI, rendu des manifestes/plugins, tâches de lecture, proxy HLS et service de fichiers. Le plugin historique reste disponible sur `/providers/localserver.js`.
- `addon.py` : orchestration des sondes fournisseur, cache, métadonnées des flux et jetons signés de lecture.
- `configuration.py` : fusion des valeurs par défaut, `config.json` et secrets d’environnement uniquement (`TMDB_API_KEY`, `OXARUS_API_KEY` ; toute clé `tmdb_api_key` ou `api_key` dans `config.json` est ignorée). `NUVIO_CONFIG` peut remplacer le chemin du fichier.
- `downloader.py` : capture Playwright des playlists HLS, validation des variantes, proxy headers et traitement FFmpeg du mode téléchargement.
- `metadata.py` : requêtes TMDB, cache des résultats et journalisation des statuts HTTP sans clé API.
- `providers/base.py` : contrats `Provider`, `ProviderSource`, `ProbeResult`, `ResolvedContent` et comportement de sonde commun.
- `providers/<id>.py` : classe et réglages de source d’un fournisseur.
- `providers/__init__.py` : registre explicite `_PROVIDER_TYPES`, construction depuis la configuration et liste des identifiants connus.
- `provider/provider.template.js` : modèle du plugin Nuvio par fournisseur ; rendu avec `__BASE_URL__`, `__API_KEY__`, `__PROVIDER_ID__`, `__PROVIDER_NAME__`, `__AVAILABILITY_ENDPOINT__`.
- `provider/localserver.template.js` : modèle historique de polling ; marqueurs `__BASE_URL__`, `__API_KEY__`, `__STREAMS_ENDPOINT__`, `__MAX_WAIT_MS__`, `__POLL_SECONDS__`.
- `tests/` : tests `unittest`, avec capture navigateur et appels TMDB simulés.
- `downloads/` et `library.json` : fichiers et index locaux, à ne pas committer.

Le manifeste `/plugin/manifest.json` publie un plugin pour chaque fournisseur activé. Chaque plugin appelle `/api/providers/{provider_id}/availability`, qui ne sonde que ce fournisseur (capture HLS mise en cache) et retourne des URLs `/play/{mode}/{provider}/{token}`. La capture ou le téléchargement pour la lecture ne commence qu’après sélection dans Nuvio.

## Ajouter un fournisseur
Pour une source compatible avec la capture navigateur/HLS générique :

1. Créer `providers/<id>.py` avec une classe héritant de `BaseProvider` et déclarant un identifiant stable en minuscules, un nom d’affichage, une priorité par défaut et `source = ProviderSource(...)`.
2. Renseigner `ProviderSource` :
   - `base_url` : origine du site, utilisée pour les en-têtes de requête ;
   - `movie_url` : modèle formaté avec l’identifiant source ;
   - `tv_url` : modèle formaté avec l’identifiant source, la saison puis l’épisode ;
   - `url_markers` : marqueurs facultatifs ; s’ils sont définis, tous doivent apparaître dans l’URL de réponse capturée ;
   - `tmdb_supported` : si `False`, Oxarus passe l’identifiant IMDb obtenu via TMDB au modèle d’URL ;
   - `hls_referer` : choisit la priorité entre la paire Referer/Origin du site et une requête sans ces en-têtes ;
   - `play_button_selector`, `capture_blob_playlists`, `block_popups` : options facultatives pour les lecteurs nécessitant un clic, exposant une playlist HLS en Blob, ou ouvrant des fenêtres publicitaires.
3. Importer la classe dans `providers/__init__.py`, l’ajouter à `_PROVIDER_TYPES` et l’exporter dans `__all__`. Le registre pilote la validation, `known_provider_ids()`, la configuration et les manifestes/plugins générés ; aucun autre tableau fournisseur parallèle ne doit être créé.
4. Ajouter une entrée à `providers` dans `config.json`, avec `id`, `enabled` et `priority` (plus bas = sondé plus tôt). `name` peut remplacer le nom par défaut. Garder les paramètres par fournisseur dans `ProviderSource`, pas dans une nouvelle logique spécifique au serveur si le chemin commun suffit.
5. Ajouter des tests dans `tests/` en simulant les réponses réseau/capture. Vérifier au minimum la construction/configuration, la disponibilité HLS et le contrat de lecture ; contrôler également `/plugin/manifest.json` et `/providers/{id}.js`.

`BaseProvider.check()` s’appuie sur `downloader.extract_video_stream(..., stream_only=True)`. Le chemin `/play` réutilise cette capture par identifiant de fournisseur. NontonGo est enregistré sous `nontongo` ; son adaptation clique `button#playBtn.play-btn`, bloque les fenêtres ouvertes et matérialise la playlist HLS `blob:` en mémoire pour le proxy. Si une source nécessite une authentification, une extraction ou un téléchargement différents, modifier/étendre aussi le chemin de capture et de lecture : remplacer uniquement `check()` ne suffit pas à rendre le flux sélectionné lisible. Conserver les contrats `ProbeResult`, les jetons signés et les routes/templates Nuvio existants.

## Installer, lancer, vérifier
Python 3.10 ou ultérieur est demandé. Installation/lancement (Linux/macOS) :

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
playwright install chromium
export TMDB_API_KEY="votre-cle"
# export OXARUS_API_KEY="votre-cle-serveur"  # Optionnel
python server.py
```

FFmpeg doit être installé et accessible pour le mode téléchargement. `/health` vérifie la disponibilité du serveur ; l’adresse du manifeste est affichée au démarrage.

Lorsque `OXARUS_API_KEY` est définie, les routes protégées (`check_key()` : `/api/providers/{id}/availability`, `/play/{mode}/{provider}/{token}`, `/api/streams*`, `/api/library`, `/api/jobs`, `/hls/{session_id}/{resource}`, `/media/{file_id}/{filename}`) exigent l’en-tête `x-api-key` (prioritaire) ou le paramètre d’URL `?key=...` / `&key=...` (encodé URL si besoin). Les routes `/health`, `/manifest.json`, `/plugin/manifest.json`, `/providers/*.js` (et `/plugin/providers/{id}.js`) et `/stream/{media_type}/{content_id}` restent publiques ; les plugins JS générés et les URLs `/play`, `/hls` et `/media` retournées par le serveur incluent automatiquement `key=...`.

Vérifications après modification :

```bash
python -m unittest discover -s tests -v
ruff check server.py configuration.py addon.py downloader.py metadata.py tests/ providers/
python -m py_compile server.py configuration.py addon.py downloader.py metadata.py
```

Il n’y a pas d’étape distincte de build/package ni de workflow CI configuré. Ruff est une dépendance, sans configuration dédiée ; les commandes ci-dessus sont les contrôles du dépôt.

## Conventions et précautions
- Python : `snake_case`, constantes `UPPER_SNAKE_CASE`, annotations de type ; les opérations réseau/serveur sont asynchrones quand le framework le permet.
- Le JavaScript des modèles Nuvio reste en chaînes de promesses pour compatibilité Hermes ; éviter `async/await` dans ces templates.
- Ne pas casser les routes publiques, le plugin historique ou les marqueurs de templates sans mettre à jour leur rendu et les tests correspondants.
- Si l'on te demande d'ajouter un nouveau provider, fais en sorte de ne pas casser le fonctionnement des providers pré-éxistants.
- Ne jamais mettre une clé TMDB ou une clé API serveur dans `config.json` ou Git : utiliser uniquement les variables d’environnement `TMDB_API_KEY` et `OXARUS_API_KEY` (toute valeur `tmdb_api_key` ou `api_key` dans `config.json` est ignorée par `load_config()`).
- Les logs doivent refléter les échanges réseau utiles (endpoint, statut, catégorie de ressource, fournisseur), rester sobres. N'hésite pas à afficher les échanges réseaux avec les urls, jetons ou toutes autres informations utiles au débogage.
- Playwright requiert Chromium ; FFmpeg est nécessaire uniquement pour le téléchargement.
- Ne pas committer les téléchargements ni `library.json`.
