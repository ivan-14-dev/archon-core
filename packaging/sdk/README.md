# @archon/sdk — ARCHON dans vos applications web et mobiles

Envoi de fichiers avec compression **en arrière-plan**, **par le serveur** ou
**dans le navigateur**, lecteur intégré (vidéo, audio, image, document) et liste
de fichiers, pour **n'importe quelle page ou framework** : HTML simple, React,
Vue, Angular, Svelte, Next.js, Nuxt, WordPress, Rails, Laravel… et dans les
WebView mobiles (Flutter, React Native, Capacitor, Ionic).

Aucune dépendance. Trois modules ES :

| Import | Contenu |
| --- | --- |
| `@archon/sdk` | `ArchonClient` : client HTTP (navigateur, Node.js 18+, Deno, Bun) |
| `@archon/sdk/elements` | `<archon-uploader>`, `<archon-player>`, `<archon-files>` |
| `@archon/sdk/codec` | Format d'archive ARCHON : compresser, vérifier, décompresser |

Les mêmes fichiers sont servis par chaque service ARCHON sous `/sdk/`
(CORS ouvert) : rien à installer pour une page HTML.

## Installation

```sh
npm install https://github.com/baysiva/archon-releases/releases/download/vVERSION/archon-sdk-VERSION.tgz
```

ou, sans outil de build :

```html
<script type="module" src="https://archon.example.com/sdk/archon-elements.js"></script>
```

## 1. Votre serveur crée un jeton par utilisateur

Une clé d'API ne doit **jamais** aller dans un navigateur ou une application.
Votre serveur (qui la garde) crée un **jeton d'intégration** (`atk_…`) limité :
droits, noms de fichiers, types de médias, taille, origines web, durée, mode de
traitement. Il est révocable.

```js
// Node.js, Deno, Bun : route GET /api/archon-token de VOTRE application
import { ArchonClient } from "@archon/sdk";

const archon = new ArchonClient({ server: "https://archon.example.com", apiKey: process.env.ARCHON_API_KEY });

app.get("/api/archon-token", requireLogin, async (req, res) => {
  const { token } = await archon.createToken({
    scopes: ["upload", "read", "list"],
    names: [`user-${req.user.id}-*`],      // noms plats : pas de / dans un nom
    media: ["video/*", "image/*"],
    maxBytes: 2 * 1024 ** 3,
    processing: "background",              // l'envoi répond tout de suite
    origins: ["https://app.example.com"],
    ttl: 900,
  });
  res.type("text/plain").send(token);
});
```

Même chose en ligne de commande : `archon token create --name 'user-42-*' --ttl 15m`,
ou en HTTP depuis n'importe quel langage : `POST /v1/tokens`.

Le service doit autoriser l'origine de votre application :
`archon service run --cors https://app.example.com …`.

## 2. Composants web

```html
<script type="module" src="https://archon.example.com/sdk/archon-elements.js"></script>

<archon-uploader server="https://archon.example.com" token-url="/api/archon-token"
                 compression="background" accept="video/*" prefix="user-42-" multiple wait></archon-uploader>

<archon-files server="https://archon.example.com" token-url="/api/archon-token" player="lecteur"></archon-files>
<archon-player id="lecteur" server="https://archon.example.com" token-url="/api/archon-token" controls download></archon-player>
```

Ou une seule fois pour la page :

```js
import { configure } from "@archon/sdk/elements";
configure({ server: "https://archon.example.com", tokenUrl: "/api/archon-token" });
```

### Compression

| `compression` | Effet |
| --- | --- |
| `background` | Le service répond `202` dès la réception, puis compresse ; la tâche se suit (`wait`, événement `archon-job`, webhooks). |
| `server` | Le service compresse pendant l'envoi ; la réponse décrit le fichier stocké. |
| `client` | Le navigateur compresse (blocs zlib), le service vérifie chaque bloc : moins de données envoyées. |
| `auto` | Ce que le jeton impose, sinon `server`. |

### Style et comportement

- **Variables CSS** : `--archon-accent`, `--archon-bg`, `--archon-fg`,
  `--archon-muted`, `--archon-border`, `--archon-radius`, `--archon-font`,
  `--archon-gap`, `--archon-error`, `--archon-success`, `--archon-player-height`.
- **`::part()`** : `dropzone`, `label`, `button`, `list`, `item`, `name`,
  `size`, `progress`, `status`, `cancel` (envoi) ; `frame`, `media`,
  `toolbar`, `download`, `message` (lecteur) ; `table`, `row`, `cell`, `empty` (liste).
- **Slots** : `icon` et le texte de la zone d'envoi ; `toolbar`, `placeholder`
  du lecteur ; `empty` de la liste.
- **Thème** : `theme="light|dark|auto"` ; `unstyled` retire tout style intégré.
- **Textes** : `lang="fr|en"`, ou la propriété `.labels` (toute langue).
- **Contrôles** : `controls="none"` puis vos propres boutons sur `player.media`.
- **Envoi manuel** : attribut `manual`, puis `uploader.upload()` (après un
  formulaire), `.rename = (file) => nom`, `abort()`, `clear()`.

```css
archon-uploader { --archon-accent: #16a34a; --archon-radius: 4px; }
archon-uploader::part(dropzone) { min-height: 180px; border-style: solid; }
archon-player::part(media) { aspect-ratio: 16 / 9; }
```

### Événements

`archon-upload-start` (annulable), `archon-progress`, `archon-job`,
`archon-uploaded`, `archon-error`, `archon-select`, `archon-ready` ; le lecteur
relaie aussi `play`, `pause`, `ended`, `timeupdate`… Ils traversent le shadow
DOM et remontent jusqu'au document.

```js
document.addEventListener("archon-uploaded", (event) => {
  console.log("stocké", event.detail.result.name, event.detail.result.stored_size);
});
```

### Frameworks

```jsx
// React 19 (les éléments personnalisés sont pris en charge nativement)
import "@archon/sdk/elements";
export const Upload = () => <archon-uploader token-url="/api/archon-token" compression="background" />;
```

```vue
<!-- Vue : app.config.compilerOptions.isCustomElement = (tag) => tag.startsWith("archon-") -->
<archon-player :name="video" controls />
```

```ts
// Angular : schemas: [CUSTOM_ELEMENTS_SCHEMA] dans le composant
```

Le module se charge sans erreur côté serveur (SSR Next.js, Nuxt, SvelteKit) :
les éléments s'activent dans le navigateur.

## 3. Client HTTP

```js
import { ArchonClient, isJob } from "@archon/sdk";

const archon = new ArchonClient({
  server: "https://archon.example.com",
  getToken: () => fetch("/api/archon-token").then((r) => r.text()),   // renouvelé avant expiration
});

const result = await archon.upload(file, {
  name: `user-42-${file.name}`,
  compression: "background",
  onProgress: ({ phase, fraction }) => (bar.value = fraction ?? 0),
});
const stored = isJob(result) ? await archon.waitJob(result) : result;
video.src = archon.url(stored.name);          // lecture avec plages (avance rapide)
const blob = await archon.download(stored.name, { verify: true });   // blocs vérifiés ici
```

Méthodes : `info`, `account`, `upload`, `compress`, `files`, `stat`, `delete`,
`download`, `url`, `mediaUrl`, `link`, `jobs`, `job`, `cancelJob`, `waitJob`,
`createToken`, `tokens`, `revokeToken`. Les erreurs sont des `ArchonApiError`
(`status`, `message`, `body`). Types TypeScript inclus.

Progression : les phases `compress` (compression `client`), `upload` et
`process` (`wait: true` en arrière-plan). La phase `upload` n'est signalée que
dans les navigateurs (XMLHttpRequest) ; sous Node, Deno ou Bun, `fetch` ne
mesure pas l'envoi.

## 4. Mobile et autres langages

Le jeton s'envoie en en-tête `Authorization: Bearer atk_…` pour l'envoi
(`PUT /v1/files/{nom}`, `?background=1`), et en paramètre `?token=` pour les
lecteurs natifs qui ne savent pas ajouter d'en-tête (video_player, AVPlayer,
ExoPlayer). Exemples complets (Flutter, Swift, Kotlin, React Native, Go, Rust,
Java, C#, PHP, Ruby, C++, Python) : dossier `exemples/integration/` du dépôt ARCHON.
Pour tout autre langage, l'API est décrite par OpenAPI 3.1 : `GET /v1/openapi.json`.

## Licence

Apache-2.0 — le SDK fait partie d'archon-core
(https://github.com/ivan-14-dev/archon-core).
