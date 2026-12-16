#!/bin/sh
# L'API ARCHON v1 avec curl : n'importe quel langage peut faire la même chose.
#   sh exemples/curl.sh [URL] [CLE_API]
set -eu
URL=${1:-http://127.0.0.1:8080}
AUTH=""
[ -n "${2:-}" ] && AUTH="Authorization: Bearer $2"
TMP=$(mktemp -d)
trap 'rm -rf "$TMP"' EXIT
seq 1 200000 > "$TMP/nombres.txt"

curl -fsS "$URL/v1/info"; echo

# Protocole sans état (-T envoie le fichier en flux ; -X POST car -T fait un PUT).
curl -fsS ${AUTH:+-H "$AUTH"} -X POST -T "$TMP/nombres.txt" "$URL/v1/compress?mode=ultra" -o "$TMP/nombres.archon"
curl -fsS ${AUTH:+-H "$AUTH"} -X POST -T "$TMP/nombres.archon" "$URL/v1/inspect"; echo
# stream=1 : réponse pendant l'envoi, mémoire bornée (curl est full-duplex).
curl -fsS ${AUTH:+-H "$AUTH"} -X POST -T "$TMP/nombres.archon" "$URL/v1/decompress?stream=1" -o "$TMP/copie.txt"
cmp "$TMP/nombres.txt" "$TMP/copie.txt" && echo "aller-retour identique"

# Stockage (si le service a un storage_dir).
if curl -fsS ${AUTH:+-H "$AUTH"} -o /dev/null "$URL/v1/files" 2>/dev/null; then
  curl -fsS ${AUTH:+-H "$AUTH"} -T "$TMP/nombres.txt" "$URL/v1/files/nombres.txt"; echo
  curl -fsS ${AUTH:+-H "$AUTH"} -r 0-19 "$URL/v1/files/nombres.txt" | head -3
  curl -fsS ${AUTH:+-H "$AUTH"} -X POST "$URL/v1/files/nombres.txt/link?ttl=600"; echo
  curl -fsS ${AUTH:+-H "$AUTH"} -X DELETE "$URL/v1/files/nombres.txt" && echo "supprimé"
fi
