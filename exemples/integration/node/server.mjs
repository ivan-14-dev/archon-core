// Serveur d'une application (Node.js 18+, sans dépendance) qui intègre ARCHON :
//   - sert la page web/index.html (composants ARCHON) ;
//   - GET  /api/archon-token : jeton limité à l'utilisateur connecté (la clé d'API reste ici) ;
//   - POST /webhooks/archon  : événements signés du service (fichier stocké, tâche terminée...).
//
//   archon service run --auth api-keys --storage ./donnees --cors http://127.0.0.1:3000 \
//       --webhook-url http://127.0.0.1:3000/webhooks/archon        # avec ARCHON_WEBHOOK_SECRET
//   archon service add-key mon-app --storage ./donnees             # -> clé ark_...
//   ARCHON_URL=http://127.0.0.1:8080 ARCHON_API_KEY=ark_... ARCHON_WEBHOOK_SECRET=... \
//       node exemples/integration/node/server.mjs                  # puis http://127.0.0.1:3000/
import { createHmac, timingSafeEqual } from "node:crypto";
import { readFile } from "node:fs/promises";
import { createServer } from "node:http";

// Le paquet @archon/sdk (archon-sdk-*.tgz des versions publiées), sinon les fichiers du dépôt.
const { ArchonClient } = await import("@archon/sdk")
  .catch(() => import("../../../archon/web/static/archon-client.js"));

const ARCHON_URL = (process.env.ARCHON_URL || "http://127.0.0.1:8080").replace(/\/+$/, "");
const PORT = Number(process.env.PORT || 3000);
const WEBHOOK_SECRET = process.env.ARCHON_WEBHOOK_SECRET || "";
const archon = new ArchonClient({ server: ARCHON_URL, apiKey: process.env.ARCHON_API_KEY });

// Exemple : l'utilisateur connecté viendrait de votre session (cookie, JWT...).
const currentUser = (request) => ({ id: 42 });

/** Vérifie X-Archon-Signature: t=<unix>,v1=<hex HMAC-SHA256(secret, "<t>." + corps)>. */
export function verifySignature(secret, body, header, toleranceSeconds = 300) {
  const fields = Object.fromEntries(String(header || "").split(",").map((item) => item.split("=", 2)));
  const timestamp = Number(fields.t);
  if (!secret || !Number.isFinite(timestamp) || Math.abs(Date.now() / 1000 - timestamp) > toleranceSeconds) return false;
  const expected = createHmac("sha256", secret).update(`${fields.t}.`).update(body).digest();
  const given = Buffer.from(fields.v1 || "", "hex");
  return given.length === expected.length && timingSafeEqual(given, expected);
}

async function readBody(request) {
  const chunks = [];
  for await (const chunk of request) chunks.push(chunk);
  return Buffer.concat(chunks);
}

const server = createServer(async (request, response) => {
  const { pathname } = new URL(request.url, "http://localhost");
  try {
    if (request.method === "GET" && pathname === "/") {
      const user = currentUser(request);
      const page = (await readFile(new URL("../web/index.html", import.meta.url), "utf8"))
        .replaceAll("https://archon.example.com", ARCHON_URL)
        .replaceAll("user-42-", `user-${user.id}-`);
      response.writeHead(200, { "Content-Type": "text/html; charset=utf-8" }).end(page);
    } else if (request.method === "GET" && pathname === "/api/archon-token") {
      const user = currentUser(request);
      const { token } = await archon.createToken({
        scopes: ["upload", "read", "list", "delete"],
        names: [`user-${user.id}-*`],     // ses fichiers seulement (noms plats, sans /)
        maxBytes: 2 * 1024 ** 3,
        origins: [`http://${request.headers.host}`],
        ttl: 900,                         // le SDK en redemande un avant l'expiration
        label: `web user ${user.id}`,
      });
      response.writeHead(200, { "Content-Type": "text/plain", "Cache-Control": "no-store" }).end(token);
    } else if (request.method === "POST" && pathname === "/webhooks/archon") {
      const body = await readBody(request);
      if (!verifySignature(WEBHOOK_SECRET, body, request.headers["x-archon-signature"])) {
        response.writeHead(401).end();
        return;
      }
      const event = JSON.parse(body);
      console.log(`[archon] ${event.type}`, event.data.name ?? event.data.id, event.data.stored_size ?? "");
      // Ici : mettre à jour votre base (fichier prêt, miniature à générer, notification...).
      response.writeHead(204).end();
    } else {
      response.writeHead(404).end();
    }
  } catch (error) {
    console.error(error);
    response.writeHead(502, { "Content-Type": "text/plain" }).end(String(error.message || error));
  }
});

server.listen(PORT, "127.0.0.1", () => console.log(`Application : http://127.0.0.1:${PORT}/  (ARCHON : ${ARCHON_URL})`));
