// Client ARCHON en JavaScript : navigateur (copier les fonctions) ou Node.js 18+.
//   node exemples/client.js http://127.0.0.1:8080 [cle_api]
// Depuis une autre origine, autoriser la page : archon service run --cors https://mon-site.fr

async function archon(base, path, { apiKey, method = "GET", body, type, headers = {} } = {}) {
  const response = await fetch(new URL(path, base), {
    method,
    body,
    headers: {
      ...(apiKey ? { Authorization: `Bearer ${apiKey}` } : {}),
      ...(type ? { "Content-Type": type } : {}),
      ...headers,
    },
  });
  if (!response.ok) {
    const error = await response.json().catch(() => ({ error: response.statusText }));
    throw new Error(`HTTP ${response.status}: ${error.error}`);
  }
  return response;
}

// Sans état : rien n'est conservé par le serveur.
async function compress(base, data, { apiKey, mode = "balanced" } = {}) {
  const response = await archon(base, `v1/compress?mode=${mode}`, { apiKey, method: "POST", body: data });
  return new Uint8Array(await response.arrayBuffer());
}

async function decompress(base, archive, { apiKey } = {}) {
  const response = await archon(base, "v1/decompress", {
    apiKey, method: "POST", body: archive, type: "application/vnd.archon",
  });
  return new Uint8Array(await response.arrayBuffer());
}

// Stockage : le serveur compresse, puis sert le contenu avec HTTP Range.
async function store(base, name, data, { apiKey } = {}) {
  const response = await archon(base, `v1/files/${encodeURIComponent(name)}`, { apiKey, method: "PUT", body: data });
  return response.json();
}

// Lien signé : utilisable directement dans <video src>, <audio src> ou <a href>.
async function signedUrl(base, name, { apiKey, ttl = 3600 } = {}) {
  const response = await archon(base, `v1/files/${encodeURIComponent(name)}/link?ttl=${ttl}`, {
    apiKey, method: "POST",
  });
  return new URL((await response.json()).path, base).toString();
}

async function demo(base, apiKey) {
  const text = new TextEncoder().encode("ARCHON depuis JavaScript\n".repeat(5000));
  const archive = await compress(base, text, { apiKey });
  const restored = await decompress(base, archive, { apiKey });
  console.log(`compress: ${text.length} -> ${archive.length} octets, aller-retour exact: ${
    restored.length === text.length && restored.every((byte, i) => byte === text[i])}`);

  const info = await (await archon(base, "v1/info")).json();
  if (!info.storage) return;
  const stored = await store(base, "demo-js.txt", text, { apiKey });
  console.log(`stocké : ${stored.name} ${stored.size} -> ${stored.stored_size} octets`);
  const part = await archon(base, "v1/files/demo-js.txt", { apiKey, headers: { Range: "bytes=0-23" } });
  console.log(`plage  : ${part.status} ${JSON.stringify(await part.text())}`);
  const url = await signedUrl(base, "demo-js.txt", { apiKey, ttl: 600 });
  console.log(`lien   : ${(await fetch(url)).status} ${url.slice(0, 60)}…`);
  await archon(base, "v1/files/demo-js.txt", { apiKey, method: "DELETE" });
}

if (typeof process !== "undefined" && process.argv[1] && process.argv[1].endsWith("client.js")) {
  demo(process.argv[2] || "http://127.0.0.1:8080/", process.argv[3]).catch((error) => {
    console.error(error.message);
    process.exitCode = 1;
  });
}
