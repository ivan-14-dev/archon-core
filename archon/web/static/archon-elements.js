/**
 * ARCHON SDK: web components for any web page or framework.
 *
 *   <script type="module" src="https://archon.example.com/sdk/archon-elements.js"></script>
 *
 *   <archon-uploader server="https://archon.example.com" token-url="/api/archon-token"
 *                    compression="background" accept="video/*" multiple></archon-uploader>
 *   <archon-files server="https://archon.example.com" token-url="/api/archon-token" player="viewer"></archon-files>
 *   <archon-player id="viewer" server="https://archon.example.com" token-url="/api/archon-token"
 *                  name="clip.mp4" controls></archon-player>
 *
 * Connection (per element, or once for the page with configure()):
 *   server      service URL (default: this page's origin)
 *   token       an integration token (atk_...)
 *   token-url   URL of YOUR backend returning a fresh token (text, or JSON {token})
 *   .client     property: an ArchonClient you built
 *
 * Styling, without touching the code:
 *   CSS variables  --archon-accent, --archon-bg, --archon-fg, --archon-muted,
 *                  --archon-border, --archon-radius, --archon-font, --archon-gap,
 *                  --archon-error, --archon-success
 *   ::part()       dropzone, label, button, list, item, name, size, progress,
 *                  status, cancel (uploader); frame, media, toolbar, download,
 *                  message (player); table, row, cell, empty (files)
 *   slots          uploader: default (label), "icon"; player: "toolbar",
 *                  "placeholder"; files: "empty"
 *   theme          theme="light|dark|auto"; unstyled: no built-in style at all
 *   labels         lang="fr|en" or the .labels property (any language)
 *
 * Events (bubble, cross shadow roots): archon-upload-start, archon-progress,
 * archon-uploaded, archon-job, archon-error, archon-select, archon-ready; the
 * player re-dispatches its media element's events (play, pause, ended, ...).
 */

import { ArchonClient, isJob } from "./archon-client.js";

export { ArchonClient };

const defaults = { client: null, server: null, token: null, tokenUrl: null, getToken: null };

/** Page-wide connection used by elements without their own server/token attributes. */
export function configure({ client = null, server = null, token = null, tokenUrl = null, getToken = null } = {}) {
  Object.assign(defaults, { client, server, token, tokenUrl, getToken });
}

const LABELS = {
  en: {
    drop: "Drop files here or", browse: "browse", compressing: "Compressing…", uploading: "Uploading…",
    queued: "Queued on the service", running: "Compressing on the service…", done: "Stored", failed: "Failed",
    cancelled: "Cancelled", tooLarge: "Too large (max {size})", rejected: "Type not accepted", cancel: "Cancel",
    download: "Download", empty: "No files", loading: "Loading…", saved: "{ratio} of the original",
    name: "Name", size: "Size", stored: "Stored", error: "Failed: {message}",
  },
  fr: {
    drop: "Déposez vos fichiers ici ou", browse: "parcourez", compressing: "Compression…", uploading: "Envoi…",
    queued: "En file sur le service", running: "Compression sur le service…", done: "Enregistré",
    failed: "Échec", cancelled: "Annulé", tooLarge: "Trop volumineux (max {size})", rejected: "Type refusé",
    cancel: "Annuler", download: "Télécharger", empty: "Aucun fichier", loading: "Chargement…",
    saved: "{ratio} de l'original", name: "Nom", size: "Taille", stored: "Stocké", error: "Échec : {message}",
  },
};

const BASE_CSS = `
:host { --_accent: var(--archon-accent, #2563eb); --_bg: var(--archon-bg, #ffffff); --_fg: var(--archon-fg, #111827);
  --_muted: var(--archon-muted, #6b7280); --_border: var(--archon-border, #d1d5db); --_radius: var(--archon-radius, 10px);
  --_gap: var(--archon-gap, 12px); --_error: var(--archon-error, #dc2626); --_success: var(--archon-success, #16a34a);
  display: block; font: 14px/1.45 var(--archon-font, system-ui, -apple-system, "Segoe UI", Roboto, sans-serif);
  color: var(--_fg); box-sizing: border-box; }
:host([hidden]) { display: none; }
:host([theme="dark"]) { --_bg: var(--archon-bg, #0f172a); --_fg: var(--archon-fg, #e5e7eb);
  --_muted: var(--archon-muted, #94a3b8); --_border: var(--archon-border, #334155); }
@media (prefers-color-scheme: dark) { :host([theme="auto"]) { --_bg: var(--archon-bg, #0f172a);
  --_fg: var(--archon-fg, #e5e7eb); --_muted: var(--archon-muted, #94a3b8); --_border: var(--archon-border, #334155); } }
*, *::before, *::after { box-sizing: inherit; }
button { font: inherit; cursor: pointer; border: 1px solid var(--_border); background: var(--_bg); color: var(--_fg);
  border-radius: calc(var(--_radius) / 2); padding: 2px 10px; }
button:focus-visible, .drop:focus-visible, tr:focus-visible { outline: 2px solid var(--_accent); outline-offset: 2px; }
.drop { display: flex; flex-direction: column; align-items: center; gap: 6px; padding: calc(var(--_gap) * 2);
  border: 2px dashed var(--_border); border-radius: var(--_radius); background: var(--_bg); text-align: center;
  cursor: pointer; transition: border-color .15s, background .15s; }
.drop.over { border-color: var(--_accent); background: color-mix(in srgb, var(--_accent) 8%, var(--_bg)); }
.drop[aria-disabled="true"] { opacity: .6; cursor: not-allowed; }
.browse { color: var(--_accent); text-decoration: underline; }
ul { list-style: none; margin: var(--_gap) 0 0; padding: 0; display: grid; gap: 8px; }
li { display: grid; grid-template-columns: 1fr auto auto; gap: 4px 10px; align-items: center; padding: 8px 10px;
  border: 1px solid var(--_border); border-radius: var(--_radius); background: var(--_bg); }
li progress { grid-column: 1 / -1; width: 100%; height: 6px; accent-color: var(--_accent); }
.name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 600; }
.size, .status { color: var(--_muted); font-size: 12px; }
li[data-state="done"] .status { color: var(--_success); }
li[data-state="failed"] .status, .message.error { color: var(--_error); }
.frame { position: relative; display: grid; gap: 8px; }
.media { width: 100%; max-height: var(--archon-player-height, 70vh); border-radius: var(--_radius); background: #000; }
img.media, iframe.media { background: transparent; border: 0; object-fit: contain; }
iframe.media { min-height: var(--archon-player-height, 70vh); }
audio.media { background: transparent; }
.toolbar { display: flex; gap: 8px; align-items: center; justify-content: flex-end; }
.toolbar:empty { display: none; }
a.download { color: var(--_accent); }
.message { color: var(--_muted); padding: var(--_gap); text-align: center; }
table { width: 100%; border-collapse: collapse; }
th, td { text-align: left; padding: 6px 10px; border-bottom: 1px solid var(--_border); }
th { color: var(--_muted); font-weight: 600; font-size: 12px; }
td.num, th.num { text-align: right; font-variant-numeric: tabular-nums; }
tbody tr { cursor: pointer; }
tbody tr:hover, tbody tr[aria-selected="true"] { background: color-mix(in srgb, var(--_accent) 10%, transparent); }
`;

let sharedSheet = null;
function adoptStyles(root, host) {
  if (host.hasAttribute("unstyled")) return;
  if ("adoptedStyleSheets" in root && typeof CSSStyleSheet === "function" && "replaceSync" in CSSStyleSheet.prototype) {
    if (!sharedSheet) {
      sharedSheet = new CSSStyleSheet();
      sharedSheet.replaceSync(BASE_CSS);
    }
    root.adoptedStyleSheets = [sharedSheet];
  } else {
    const style = document.createElement("style");
    style.textContent = BASE_CSS;
    root.append(style);
  }
}

function element(tag, attributes = {}, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attributes)) {
    if (value === false || value == null) continue;
    if (key === "text") node.textContent = value;
    else node.setAttribute(key, value === true ? "" : String(value));
  }
  node.append(...children);
  return node;
}

/** 1536 -> "1.5 KiB". */
export function formatSize(bytes) {
  if (bytes == null) return "-";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let value = Number(bytes);
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${unit ? value.toFixed(value < 10 ? 1 : 0) : value} ${units[unit]}`;
}

/** Stored size as a share of the original: "0.043 %", "37.5 %", "112 %" ("-" without an original size). */
export function formatRatio(stored, size, locale) {
  if (!size) return "-";
  const percent = (Number(stored) / Number(size)) * 100;
  return `${percent.toLocaleString(locale, { maximumSignificantDigits: percent < 10 ? 2 : 3 })} %`;
}

/** "500M" -> 524288000; numbers pass through; null when empty or invalid. */
export function parseSize(text) {
  if (text == null || text === "") return null;
  const match = /^\s*(\d+(?:\.\d+)?)\s*([kmgt]?)(?:i?b)?\s*$/i.exec(String(text));
  if (!match) return null;
  return Math.floor(Number(match[1]) * 1024 ** " kmgt".indexOf(match[2].toLowerCase() || " "));
}

function accepts(file, accept) {
  if (!accept) return true;
  const name = (file.name || "").toLowerCase();
  const type = (file.type || "").toLowerCase();
  return accept.split(",").map((item) => item.trim().toLowerCase()).filter(Boolean).some((rule) => {
    if (rule.startsWith(".")) return name.endsWith(rule);
    if (rule.endsWith("/*")) return type.startsWith(rule.slice(0, -1));
    return type === rule;
  });
}

const tokenFetchers = new Map();
function tokenGetter(url) {
  if (!tokenFetchers.has(url)) {
    tokenFetchers.set(url, async () => {
      const response = await fetch(url, { credentials: "include", headers: { Accept: "application/json, text/plain" } });
      if (!response.ok) throw new Error(`token-url ${url}: HTTP ${response.status}`);
      const text = (await response.text()).trim();
      return text.startsWith("{") ? JSON.parse(text).token : text;
    });
  }
  return tokenFetchers.get(url);
}

const CONNECTION = ["server", "token", "token-url"];

/** Shared behaviour: connection, labels, events. */
// Server-side rendering (Next.js, Nuxt, SvelteKit, Angular SSR): the module loads in
// Node.js without defining anything; the elements upgrade in the browser.
const ElementBase = globalThis.HTMLElement ?? class {};

class ArchonElement extends ElementBase {
  #client = null;
  #clientKey = null;
  #labels = null;

  constructor() {
    super();
    this.root = this.attachShadow({ mode: "open" });
    adoptStyles(this.root, this);
  }

  /** The ArchonClient used by this element (assign your own to share one). */
  get client() {
    const server = this.getAttribute("server");
    const token = this.getAttribute("token");
    const tokenUrl = this.getAttribute("token-url");
    if (this.#clientKey === "custom") return this.#client;
    if (server === null && token === null && tokenUrl === null && defaults.client) return defaults.client;
    const key = JSON.stringify([server, token, tokenUrl]);
    if (key !== this.#clientKey) {
      const url = tokenUrl ?? (token === null ? defaults.tokenUrl : null);
      this.#client = new ArchonClient({
        server: server ?? defaults.server ?? "",
        token: token ?? (url ? null : defaults.token),
        getToken: url ? tokenGetter(url) : (token === null ? defaults.getToken : null),
        credentials: "same-origin",
      });
      this.#clientKey = key;
    }
    return this.#client;
  }

  set client(value) {
    this.#client = value;
    this.#clientKey = value ? "custom" : null;
    this.connectionChanged?.();
  }

  /** Texts shown; assign an object to translate or reword (missing keys fall back to English). */
  get labels() {
    const lang = (this.closest("[lang]")?.getAttribute("lang") || document.documentElement.lang || "en")
      .slice(0, 2).toLowerCase();
    return { ...LABELS.en, ...(LABELS[lang] || {}), ...(this.#labels || {}) };
  }

  set labels(value) {
    this.#labels = value;
    this.render?.();
  }

  get locale() {
    return this.closest("[lang]")?.getAttribute("lang") || document.documentElement.lang || undefined;
  }

  text(key, values = {}) {
    return this.labels[key].replace(/\{(\w+)\}/g, (_, name) => values[name] ?? "");
  }

  emit(type, detail) {
    return this.dispatchEvent(new CustomEvent(type, { detail, bubbles: true, composed: true, cancelable: true }));
  }
}

// -- <archon-uploader> -------------------------------------------------------------

/**
 * Drop zone and file picker that stores files on ARCHON.
 *
 * Attributes: compression (auto|server|background|client), mode, codec,
 * accept, multiple, max-size (500M), prefix (stored name prefix), wait
 * (follow background jobs until stored), no-overwrite, manual (call
 * upload() yourself, e.g. after a form submit), disabled.
 * Methods: upload(files), clear(), abort(). Property: .rename = (file) => name.
 */
export class ArchonUploader extends ArchonElement {
  static observedAttributes = ["disabled", "accept", "multiple", "lang"];
  #input;
  #list;
  #zone;
  #controllers = new Set();
  /** Optional `(file) => storedName`. */
  rename = null;

  constructor() {
    super();
    this.#input = element("input", { type: "file", hidden: true, part: "input" });
    this.#zone = element("div", { class: "drop", part: "dropzone", role: "button", tabindex: "0" });
    this.#list = element("ul", { part: "list", "aria-live": "polite" });
    this.root.append(this.#zone, this.#list);
    this.#zone.addEventListener("click", () => this.#pick());
    this.#zone.addEventListener("keydown", (event) => {
      if (event.key === "Enter" || event.key === " ") {
        event.preventDefault();
        this.#pick();
      }
    });
    for (const type of ["dragenter", "dragover"]) {
      this.#zone.addEventListener(type, (event) => {
        event.preventDefault();
        if (!this.disabled) this.#zone.classList.add("over");
      });
    }
    for (const type of ["dragleave", "drop"]) {
      this.#zone.addEventListener(type, () => this.#zone.classList.remove("over"));
    }
    this.#zone.addEventListener("drop", (event) => {
      event.preventDefault();
      if (!this.disabled) this.#selected([...event.dataTransfer.files]);
    });
    this.#input.addEventListener("change", () => {
      this.#selected([...this.#input.files]);
      this.#input.value = "";
    });
    this.pending = [];
  }

  connectedCallback() { this.render(); }
  attributeChangedCallback() { this.render(); }

  get disabled() { return this.hasAttribute("disabled"); }
  set disabled(value) { this.toggleAttribute("disabled", Boolean(value)); }

  render() {
    this.#input.accept = this.getAttribute("accept") || "";
    this.#input.multiple = this.hasAttribute("multiple");
    this.#zone.setAttribute("aria-disabled", String(this.disabled));
    const label = element("span", { part: "label" }, `${this.text("drop")} `,
      element("span", { class: "browse", part: "button", text: this.text("browse") }));
    this.#zone.replaceChildren(element("slot", { name: "icon" }), element("slot", {}, label), this.#input);
  }

  #pick() {
    if (!this.disabled) this.#input.click();
  }

  #selected(files) {
    if (!this.hasAttribute("multiple")) files = files.slice(0, 1);
    if (!files.length) return;
    if (this.hasAttribute("manual")) {
      this.pending = files;
      this.emit("archon-select", { files });
      return;
    }
    this.upload(files);
  }

  /** Upload files (default: those selected in manual mode); resolves with the results. */
  async upload(files = this.pending) {
    this.pending = [];
    return Promise.all([...files].map((file) => this.#uploadOne(file)));
  }

  /** Cancel the uploads in progress. */
  abort() {
    for (const controller of this.#controllers) controller.abort();
  }

  /** Remove finished items from the list. */
  clear() {
    for (const item of [...this.#list.children]) if (item.dataset.state !== "active") item.remove();
  }

  async #uploadOne(file) {
    const name = (this.getAttribute("prefix") || "") + (this.rename ? this.rename(file) : file.name);
    const progress = element("progress", { part: "progress", max: "1" });
    const status = element("span", { class: "status", part: "status" });
    const cancel = element("button", { type: "button", part: "cancel", "aria-label": this.text("cancel"), text: "×" });
    const item = element("li", { part: "item", "data-state": "active" },
      element("span", { class: "name", part: "name", title: name, text: name }),
      element("span", { class: "size", part: "size", text: formatSize(file.size) }), cancel, progress, status);
    this.#list.append(item);
    const finish = (state, message) => {
      item.dataset.state = state;
      status.textContent = message;
      cancel.hidden = true;
      if (state === "done") progress.value = 1;
      else progress.removeAttribute("value");
    };
    const maxSize = parseSize(this.getAttribute("max-size"));
    if (!accepts(file, this.getAttribute("accept"))) {
      finish("failed", this.text("rejected"));
      this.emit("archon-error", { file, name, error: new Error("type not accepted") });
      return null;
    }
    if (maxSize != null && file.size > maxSize) {
      finish("failed", this.text("tooLarge", { size: formatSize(maxSize) }));
      this.emit("archon-error", { file, name, error: new Error("file too large") });
      return null;
    }
    if (!this.emit("archon-upload-start", { file, name })) {
      item.remove();
      return null;
    }
    const controller = new AbortController();
    this.#controllers.add(controller);
    cancel.addEventListener("click", () => controller.abort());
    try {
      let result = await this.client.upload(file, {
        name, signal: controller.signal, compression: this.getAttribute("compression") || "auto",
        mode: this.getAttribute("mode") || undefined, codec: this.getAttribute("codec") || undefined,
        overwrite: !this.hasAttribute("no-overwrite"),
        onProgress: (event) => {
          progress.value = event.fraction ?? 0;
          status.textContent = this.text(event.phase === "compress" ? "compressing" : "uploading");
          this.emit("archon-progress", { file, name, ...event });
        },
      });
      if (isJob(result)) {
        this.emit("archon-job", { file, name, job: result });
        if (!this.hasAttribute("wait")) {
          finish("queued", this.text("queued"));
          return result;
        }
        status.textContent = this.text("queued");
        result = await this.client.waitJob(result, {
          signal: controller.signal,
          onProgress: (job) => {
            progress.value = job.progress ?? 0;
            status.textContent = this.text(job.status === "running" ? "running" : "queued");
            this.emit("archon-progress", { file, name, phase: "process", fraction: job.progress, job });
          },
        });
      }
      finish("done", `${this.text("done")} · ${this.text("saved", {
        ratio: formatRatio(result.stored_size, result.size, this.locale) })}`);
      this.emit("archon-uploaded", { file, name, result });
      return result;
    } catch (error) {
      const aborted = error?.name === "AbortError";
      finish("failed", aborted ? this.text("cancelled") : this.text("error", { message: error.message }));
      this.emit("archon-error", { file, name, error });
      return null;
    } finally {
      this.#controllers.delete(controller);
    }
  }
}

// -- <archon-player> -----------------------------------------------------------------

const KINDS = {
  video: ["mp4", "m4v", "webm", "mkv", "mov", "ogv"],
  audio: ["mp3", "m4a", "aac", "ogg", "oga", "opus", "wav", "flac"],
  image: ["png", "jpg", "jpeg", "gif", "webp", "avif", "svg", "bmp"],
  document: ["pdf", "txt", "html", "htm"],
};
const MEDIA_EVENTS = ["loadedmetadata", "canplay", "play", "playing", "pause", "ended", "timeupdate", "seeking",
  "seeked", "volumechange", "ratechange", "waiting", "error", "load"];
const MEDIA_FLAGS = ["autoplay", "muted", "loop", "playsinline"];

function kindOf(name) {
  const extension = (name || "").split(".").pop().toLowerCase();
  return Object.keys(KINDS).find((kind) => KINDS[kind].includes(extension)) || "file";
}

/**
 * Plays a stored file in place: the service decompresses with HTTP Range, so
 * seeking works at once in long videos.
 *
 * Attributes: name (stored file) or src (a signed link), kind
 * (video|audio|image|document|file, default: from the name), controls
 * (native controls; controls="none" to build your own with .media), autoplay,
 * muted, loop, playsinline, poster, preload, download (show a download link),
 * verify (fetch the archive and check every block here before showing: small
 * files), ttl (signed link seconds, API key clients).
 * Properties: .media (the <video>/<audio>/<img>/<iframe>), play(), pause(), reload().
 */
export class ArchonPlayer extends ArchonElement {
  static observedAttributes = ["name", "src", "kind", "controls", "poster", "preload", "download", "verify", "ttl",
    "lang", ...MEDIA_FLAGS, ...CONNECTION];
  #frame;
  #media = null;
  #objectUrl = null;
  #generation = 0;

  constructor() {
    super();
    this.#frame = element("div", { class: "frame", part: "frame" });
    this.root.append(this.#frame);
  }

  connectedCallback() { this.reload(); }
  disconnectedCallback() { this.#release(); }

  attributeChangedCallback(name, previous, value) {
    if (previous === value || !this.isConnected) return;
    if (MEDIA_FLAGS.includes(name) && this.#media) this.#media.toggleAttribute(name, value !== null);
    else this.reload();
  }

  connectionChanged() {
    if (this.isConnected) this.reload();
  }

  get name() { return this.getAttribute("name"); }
  set name(value) { this.setAttribute("name", value); }

  /** The inner media element, for custom controls. */
  get media() { return this.#media; }

  play() { return this.#media?.play?.(); }
  pause() { this.#media?.pause?.(); }

  #release() {
    if (this.#objectUrl) URL.revokeObjectURL(this.#objectUrl);
    this.#objectUrl = null;
  }

  #message(text, error = false) {
    this.#frame.replaceChildren(element("div", { class: error ? "message error" : "message", part: "message",
      role: error ? "alert" : "status", text }));
  }

  render() { this.reload(); }

  /** Load (again) the current file. */
  async reload() {
    const generation = ++this.#generation;
    this.#release();
    const name = this.getAttribute("name");
    const src = this.getAttribute("src");
    this.#media = null;
    if (!name && !src) {
      this.#frame.replaceChildren(element("slot", { name: "placeholder" }));
      return;
    }
    this.#message(this.text("loading"));
    const kind = this.getAttribute("kind") || kindOf(name || new URL(src, location.href).pathname);
    try {
      let url;
      if (src) url = src;
      else if (this.hasAttribute("verify")) {
        const blob = await this.client.download(name, { verify: true });
        this.#objectUrl = URL.createObjectURL(blob);
        url = this.#objectUrl;
      } else {
        url = await this.client.mediaUrl(name, { ttl: Number(this.getAttribute("ttl")) || 3600 });
      }
      if (generation !== this.#generation) return;
      this.#show(kind, url, name);
      this.emit("archon-ready", { name, kind, url });
    } catch (error) {
      if (generation !== this.#generation) return;
      this.#message(this.text("error", { message: error.message }), true);
      this.emit("archon-error", { name, error });
    }
  }

  #show(kind, url, name) {
    const tag = { video: "video", audio: "audio", image: "img", document: "iframe" }[kind];
    const toolbar = element("div", { class: "toolbar", part: "toolbar" }, element("slot", { name: "toolbar" }));
    const parts = [];
    if (tag) {
      const media = element(tag, { class: "media", part: "media" });
      if (tag === "img") media.alt = name || "";
      if (tag === "iframe") media.title = name || "";
      if (tag === "video" || tag === "audio") {
        const controls = this.getAttribute("controls");
        media.controls = controls !== null && controls !== "none";
        for (const flag of MEDIA_FLAGS) media.toggleAttribute(flag, this.hasAttribute(flag));
        if (this.hasAttribute("poster")) media.poster = this.getAttribute("poster");
        media.preload = this.getAttribute("preload") || "metadata";
      }
      for (const type of MEDIA_EVENTS) {
        media.addEventListener(type, (event) => this.dispatchEvent(new Event(event.type)));
      }
      media.src = url;
      this.#media = media;
      parts.push(media);
    }
    if (!tag || this.hasAttribute("download")) {
      const link = element("a", { class: "download", part: "download", href: url, download: name || "",
        text: `${this.text("download")}${name ? ` ${name}` : ""}` });
      if (!this.#objectUrl && !url.startsWith("blob:")) {
        const download = new URL(url, location.href);
        download.searchParams.set("download", "1");
        link.href = download.toString();
      }
      toolbar.prepend(link);
    }
    this.#frame.replaceChildren(...parts, toolbar);
  }
}

// -- <archon-files> --------------------------------------------------------------------

/**
 * Stored files of the account (or of what the token allows).
 * Attributes: pattern ('*.mp4'), player (id of an <archon-player> to show
 * the selected file), columns ("name size stored"), refresh (seconds).
 * Refreshes after every archon-uploaded event of the page.
 * Methods: refresh(). Event: archon-select {file}.
 */
export class ArchonFiles extends ArchonElement {
  static observedAttributes = ["pattern", "columns", "refresh", "lang", ...CONNECTION];
  #files = [];
  #timer = null;
  #selected = null;
  #onUploaded = () => this.refresh();

  connectedCallback() {
    document.addEventListener("archon-uploaded", this.#onUploaded);
    this.#schedule();
    this.refresh();
  }

  disconnectedCallback() {
    document.removeEventListener("archon-uploaded", this.#onUploaded);
    clearInterval(this.#timer);
  }

  attributeChangedCallback(name, previous, value) {
    if (previous === value || !this.isConnected) return;
    if (name === "refresh") this.#schedule();
    if (name === "columns" || name === "lang") this.render();
    else this.refresh();
  }

  connectionChanged() {
    if (this.isConnected) this.refresh();
  }

  #schedule() {
    clearInterval(this.#timer);
    const seconds = Number(this.getAttribute("refresh"));
    this.#timer = seconds > 0 ? setInterval(() => this.refresh(), seconds * 1000) : null;
  }

  /** The files shown. */
  get files() { return this.#files; }

  async refresh() {
    try {
      const listing = await this.client.files({ pattern: this.getAttribute("pattern") || undefined });
      this.#files = listing.files || [];
      this.render();
    } catch (error) {
      this.root.replaceChildren(element("div", { class: "message error", part: "message", role: "alert",
        text: this.text("error", { message: error.message }) }));
      this.emit("archon-error", { error });
    }
  }

  render() {
    const columns = (this.getAttribute("columns") || "name size stored").split(/\s+/).filter(Boolean);
    if (!this.#files.length) {
      this.root.replaceChildren(element("slot", { name: "empty" },
        element("div", { class: "message", part: "empty", text: this.text("empty") })));
      return;
    }
    const heads = { name: [this.text("name"), ""], size: [this.text("size"), "num"], stored: [this.text("stored"), "num"] };
    const cells = {
      name: (file) => file.name,
      size: (file) => formatSize(file.size),
      stored: (file) => (file.size ? `${formatSize(file.stored_size)} (${formatRatio(file.stored_size, file.size, this.locale)})`
        : formatSize(file.stored_size)),
    };
    const shown = columns.filter((column) => cells[column]);
    const head = element("tr", {}, ...shown.map((column) => element("th", { class: heads[column][1], scope: "col",
      text: heads[column][0] })));
    const rows = this.#files.map((file) => {
      const row = element("tr", { part: "row", tabindex: "0", "aria-selected": String(file.name === this.#selected) },
        ...shown.map((column) => element("td", { part: "cell", class: heads[column][1], text: cells[column](file) })));
      const select = () => this.#select(file);
      row.addEventListener("click", select);
      row.addEventListener("keydown", (event) => {
        if (event.key === "Enter" || event.key === " ") {
          event.preventDefault();
          select();
        }
      });
      return row;
    });
    this.root.replaceChildren(element("table", { part: "table" }, element("thead", {}, head),
      element("tbody", {}, ...rows)));
  }

  #select(file) {
    this.#selected = file.name;
    if (!this.emit("archon-select", { file })) return;
    const player = this.getAttribute("player") && document.getElementById(this.getAttribute("player"));
    if (player) {
      if (!player.hasAttribute("server") && !player.hasAttribute("token") && !player.hasAttribute("token-url")) {
        player.client = this.client;
      }
      player.setAttribute("name", file.name);
    }
    this.render();
  }
}

for (const [tag, constructor] of [["archon-uploader", ArchonUploader], ["archon-player", ArchonPlayer],
  ["archon-files", ArchonFiles]]) {
  if (globalThis.customElements && !customElements.get(tag)) customElements.define(tag, constructor);
}
