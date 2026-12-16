# Intégrer ARCHON dans une application

Exemples complets pour que les utilisateurs d'une application **envoient leurs
fichiers** à ARCHON (compression en arrière-plan, pendant l'envoi ou dans le
navigateur), **les retrouvent** et **les lisent** (vidéo, audio, image, PDF), avec
le style et les fonctions choisis par l'application.

## Principe

```text
 navigateur / mobile                 votre backend                      ARCHON
 ───────────────────                 ─────────────                      ──────
 GET /api/archon-token  ───────────▶ clé d'API ark_... (secrète)
                                     POST /v1/tokens  ─────────────────▶ jeton atk_... limité :
                        ◀─────────── atk_...                              user-42-*, 15 min, 2 Go,
 PUT /v1/files/user-42-clip.mp4 ─────────────────────────────────────────▶ video/*, origine...
     (Bearer atk_..., ?background=1)                                       202 + tâche
 GET /v1/jobs/job_...  ──────────────────────────────────────────────────▶ done
                                     POST /webhooks/archon ◀───────────── file.stored (signé)
 <video src=".../v1/files/user-42-clip.mp4?token=atk_..."> ─────────────▶ lecture par plages
```

* La **clé d'API** (`ark_...`) ne quitte jamais le backend.
* Le **jeton d'intégration** (`atk_...`) est court et restreint : noms de fichiers
  (`user-42-*`), droits (`upload`, `read`, `list`, `delete`, `share`), types de
  média, taille maximale, origine web, et éventuellement le traitement, le mode et
  le codec imposés.
* Le traitement de l'envoi :

  | `compression` | Où | Réponse | Pour |
  |---|---|---|---|
  | `background` | service, après l'envoi | `202` + tâche `/v1/jobs/{id}` | gros fichiers, réponse immédiate |
  | `server` | service, pendant l'envoi | `201` fichier stocké | fichiers moyens |
  | `client` | navigateur ou Node (JavaScript) | `201` | moins de données envoyées |

* Les **webhooks** (`file.stored`, `file.deleted`, `job.completed`, `job.failed`)
  sont signés : `X-Archon-Signature: t=<unix>,v1=<HMAC-SHA256(secret, "<t>." + corps)>`.
  Refusez une signature invalide ou de plus de 5 minutes.

## Démarrer le service pour les exemples

```bash
archon service add-key mon-app --storage ./donnees           # affiche la clé ark_... une seule fois
export ARCHON_WEBHOOK_SECRET=$(openssl rand -hex 32)          # secret partagé avec l'application
archon service run --auth api-keys --storage ./donnees --port 8080 \
    --cors http://127.0.0.1:3000 \
    --webhook-url http://127.0.0.1:3000/webhooks/archon
```

Un jeton pour essayer sans backend :

```bash
export ARCHON_URL=http://127.0.0.1:8080 ARCHON_API_KEY=ark_...
TOKEN=$(archon token create --name 'user-42-*' --scope upload --scope read --scope list --ttl 15m)
```

## Exemples

| Plateforme | Fichier | Contenu | Lancer |
|---|---|---|---|
| Page web (HTML, React, Vue, Angular, Svelte) | [`web/index.html`](web/index.html) | `<archon-uploader>`, `<archon-files>`, `<archon-player>` ; choix de la compression ; style par variables CSS, `::part()` et slots ; journal des événements | servie par l'exemple Node |
| Node.js (serveur) | [`node/server.mjs`](node/server.mjs) | sert la page, route `/api/archon-token`, webhooks signés ; sans dépendance | `ARCHON_URL=… ARCHON_API_KEY=… ARCHON_WEBHOOK_SECRET=… node node/server.mjs` |
| Python (Flask, Django, FastAPI) | [`python/app_flask.py`](python/app_flask.py) | route du jeton et webhooks avec `archon.client` et `verify_signature` | `ARCHON_API_KEY=… ARCHON_WEBHOOK_SECRET=… python python/app_flask.py` |
| Python (script) | [`python/upload.py`](python/upload.py) | envoi en arrière-plan et suivi de la tâche | `python python/upload.py URL atk_… video.mp4 user-42-video.mp4` |
| Java 11+ (Spring, Jakarta) | [`java/ArchonExample.java`](java/ArchonExample.java) | `java.net.http` : jeton, envoi, suivi, `verifySignature` | `java java/ArchonExample.java URL ark_… FICHIER NOM` |
| Go | [`go/main.go`](go/main.go) | bibliothèque standard : jeton, envoi, suivi, `WebhookHandler` | `go run go/main.go URL ark_… FICHIER NOM` |
| PHP 8 (Laravel, Symfony, WordPress) | [`php/archon.php`](php/archon.php) | sans extension : jeton, envoi, suivi, webhooks | `php php/archon.php URL ark_… FICHIER NOM` |
| Ruby (Rails, Sinatra) | [`ruby/archon.rb`](ruby/archon.rb) | `Net::HTTP` : jeton, envoi en flux, webhooks | `ruby ruby/archon.rb URL ark_… FICHIER NOM` |
| Rust | [`rust/`](rust/src/main.rs) | `reqwest` : jeton, envoi en flux, suivi, `verify_signature` | `cargo run --manifest-path rust/Cargo.toml -- URL ark_… FICHIER NOM` |
| C# / .NET 8 (ASP.NET Core, MAUI, Unity) | [`csharp/Archon.cs`](csharp/Archon.cs) | `HttpClient` : jeton, envoi, suivi, `VerifySignature` | voir l'en-tête du fichier |
| C / C++ | [`cpp/archon_upload.cpp`](cpp/archon_upload.cpp) | libcurl : envoi en flux avec un jeton, suivi, lecture par plages | `g++ -std=c++17 cpp/archon_upload.cpp -lcurl` |
| Flutter / Dart | [`flutter/archon.dart`](flutter/archon.dart) | `package:http` : envoi en flux avec progression, suivi, `video_player` | dans une application Flutter |
| React Native / Expo | [`react-native/ArchonUpload.tsx`](react-native/ArchonUpload.tsx) | `@archon/sdk`, `expo-document-picker`, `expo-video` | dans une application Expo |
| Swift (iOS, macOS) | [`swift/ArchonUpload.swift`](swift/ArchonUpload.swift) | `URLSession` avec progression, suivi, `AVPlayer` | dans une application Xcode |
| Kotlin (Android) | [`kotlin/ArchonUpload.kt`](kotlin/ArchonUpload.kt) | OkHttp avec progression, suivi, Media3 ExoPlayer | dans une application Android |
| Tout autre langage | `GET /v1/openapi.json` | OpenAPI 3.1 | `openapi-generator generate -i …/v1/openapi.json -g <langage>` |

Les lecteurs natifs (AVPlayer, ExoPlayer, `video_player`, `expo-video`) lisent
directement l'URL `/v1/files/{nom}?token=atk_…` : le service répond aux plages
HTTP (`Range`), donc l'avance rapide fonctionne. Préférez des jetons courts : une
URL avec jeton peut apparaître dans les journaux d'un proxy.

## Ce qui a été vérifié

Contre un service ARCHON réel (`--auth api-keys`, CORS, webhooks signés) :

| Exemple | Vérification |
|---|---|
| web + Node | Chromium (Playwright) : envois `background`, `server` et `client`, liste, lecteur vidéo, webhooks reçus et vérifiés, webhook falsifié refusé (401) |
| Python, Flask | envoi + suivi ; route du jeton ; webhook signé accepté (204), falsifié refusé (401) |
| Java 17, PHP 8.5 | envoi + suivi ; signatures (valide, mauvais secret, en-tête illisible) |
| Go, Ruby, C++ | conteneurs `golang:alpine`, `ruby:alpine`, Alpine + g++/libcurl : envoi + suivi (+ lecture par plages en C++) ; signatures ; `gofmt`, `go vet` |
| Rust, C# | Rust 1.100 et .NET 8 : compilation sans avertissement, envoi + suivi, test des signatures |
| Flutter / Dart | partie Dart (sans `video_player`) : `dart analyze`, envoi en flux, suivi, lecture par plages |
| React Native | vérification de types stricte (`tsc`) avec `react-native`, `expo-video`, `expo-document-picker` et `@archon/sdk` ; non exécuté sur appareil |
| Swift, Kotlin | **non compilés ici** (Xcode et le SDK Android ne sont pas disponibles) : à adapter et tester dans votre projet |

## Aller plus loin

* Paquet JavaScript et composants : [`packaging/sdk/README.md`](../../packaging/sdk/README.md).
* Jetons, tâches, webhooks et API : `docs/integrations.rst` et `docs/http-api-v1.rst`.
* Console web, onglet **Applications et SDK** : création de jetons, suivi des
  tâches et des webhooks, générateur de code des composants.
