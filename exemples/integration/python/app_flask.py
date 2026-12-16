"""Backend Flask d'une application qui intègre ARCHON (Django, FastAPI : même logique).

* ``GET /api/archon-token`` : jeton limité à l'utilisateur connecté, pour les
  composants web (token-url) ou une application mobile ; la clé d'API reste ici.
* ``POST /webhooks/archon`` : événements signés du service.

    python -m pip install flask archon-engine
    ARCHON_URL=http://127.0.0.1:8080 ARCHON_API_KEY=ark_... ARCHON_WEBHOOK_SECRET=... \\
        python exemples/integration/python/app_flask.py          # http://127.0.0.1:5000/
"""

import os

from flask import Flask, abort, request

from archon.client import ArchonClient
from archon.web.webhooks import verify_signature

app = Flask(__name__)
archon = ArchonClient(os.environ.get("ARCHON_URL", "http://127.0.0.1:8080"), os.environ["ARCHON_API_KEY"])
WEBHOOK_SECRET = os.environ.get("ARCHON_WEBHOOK_SECRET", "")


def current_user_id():
    return 42  # votre session : flask_login.current_user.id, request.user.id (Django)...


@app.get("/api/archon-token")
def archon_token():
    user = current_user_id()
    token = archon.create_token(scopes=["upload", "read", "list"], names=[f"user-{user}-*"],
                                media=["video/*", "audio/*", "image/*"], max_bytes=2 * 1024 ** 3,
                                processing="background", origins=[request.host_url.rstrip("/")], ttl=900,
                                label=f"web user {user}")
    return token["token"], 200, {"Content-Type": "text/plain", "Cache-Control": "no-store"}


@app.post("/webhooks/archon")
def archon_webhook():
    body = request.get_data()
    if not verify_signature(WEBHOOK_SECRET, body, request.headers.get("X-Archon-Signature", "")):
        abort(401)
    event = request.get_json()
    if event["type"] in ("file.stored", "job.completed"):
        app.logger.warning("ARCHON %s %s", event["type"], event["data"].get("name"))
        # Ici : marquer le fichier comme prêt dans votre base, notifier l'utilisateur...
    return "", 204


if __name__ == "__main__":
    app.run(port=int(os.environ.get("PORT", 5000)))
