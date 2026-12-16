<div align="center">

```text
 █████╗ ██████╗  ██████╗██╗  ██╗ ██████╗ ███╗   ██╗
██╔══██╗██╔══██╗██╔════╝██║  ██║██╔═══██╗████╗  ██║
███████║██████╔╝██║     ███████║██║   ██║██╔██╗ ██║
██╔══██║██╔══██╗██║     ██╔══██║██║   ██║██║╚██╗██║
██║  ██║██║  ██║╚██████╗██║  ██║╚██████╔╝██║ ╚████║
╚═╝  ╚═╝╚═╝  ╚═╝ ╚═════╝╚═╝  ╚═╝ ╚═════╝ ╚═╝  ╚═══╝
        archon-core · format ouvert · codec · CLI
```

### Compression sans perte par blocs vérifiés — le cœur open source d'ARCHON

[![Licence](https://img.shields.io/badge/licence-Apache--2.0-blue?style=flat-square)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white)](#installation)
[![Tests](https://img.shields.io/github/actions/workflow/status/ivan-14-dev/archon-core/tests.yml?style=flat-square&label=tests)](.github/workflows/tests.yml)

</div>

---

## Présentation

**archon-core** est la partie open source d'ARCHON : le **format d'archive
ARCHON v2**, le **codec** par blocs vérifiés, la **ligne de commande** et le
**décodeur JavaScript** qui décompresse dans le navigateur.

Les données sont découpées en blocs de 4 Kio à 8 Mio ; chaque bloc est
compressé (zstd, zlib ou lzma) puis scellé par un SHA-256, et **aucun octet
n'est livré avant d'avoir été vérifié**. Le format permet la lecture partielle
(par plages d'octets) sans tout décompresser.

| Dans ce dépôt (Apache 2.0) | Hors de ce dépôt (éditions ARCHON) |
| --- | --- |
| Format ARCHON v2 et index de plages (`docs/`) | Service HTTP(S) : comptes, OpenID Connect, quotas, liens signés |
| Codec, bibliothèque Python, lecture partielle | Stockage S3 et règles de routage |
| CLI : `compress`, `decompress`, `inspect`, `stream`, `serve`, archives zip/rar/7z | Direct (live) et lecteur de direct |
| Décodeur JavaScript (`archon.js`, `zstd.js`, `lzma.js`) et SDK web | Interface web, application de bureau, image Docker |
| Commandes clientes et exemples d'intégration (14 langages) | |

Les éditions complètes (service, direct, bureau) sont publiées sur
[archon-releases](https://github.com/baysiva/archon-releases). Elles lisent et
écrivent exactement le même format : une archive produite par `archon-core`
s'ouvre partout, et inversement.

## Installation

```sh
git clone https://github.com/ivan-14-dev/archon-core
cd archon-core
python -m pip install .
archon --version
```

Python 3.11 ou plus. Sous Python 3.14, zstd vient de la bibliothèque standard
(`compression.zstd`) ; avant, de `backports.zstd`.

## Utilisation

```sh
archon compress document.bin -o document.archon -m balanced
archon inspect document.archon
archon decompress document.archon -o document-restaure.bin
archon stream document.archon --start 10 --end 100      # lecture partielle
archon serve video.mp4.archon --port 8080               # lecture média avec recherche

tar -c dossier | archon compress - -o dossier.tar.archon
archon compress base.sqlite -m boost                    # taille minimale (lzma 9e)
```

Modes : `fast`, `balanced` (défaut), `ultra`, `boost`. `--workers N` règle le
parallélisme, `--progress` affiche la progression.

### Bibliothèque Python

```python
import archon

data = open("document.bin", "rb").read()
packed = archon.compress(data)
assert archon.decompress(packed) == data
```

Voir `exemples/protocole_bibliotheque.py` pour l'API complète.

### Dans le navigateur

`archon/web/static/archon.js` décode une archive ARCHON v2 en JavaScript pur
(avec `zstd.js` et `lzma.js`), sans serveur. Le SDK npm se construit avec
`packaging/sdk/build.sh`.

### Accélération native (Rust)

```sh
python -m pip install ./native .     # ou : pip install "archon-core[native]"
archon edition                        # affiche « Native codec: archon-native … »
```

Le module `archon-native` (Rust) encode les blocs zstd et vérifie/décode les
blocs raw, zlib et zstd hors du verrou de Python : mêmes archives, mêmes
refus (fuzzing différentiel), jusqu'à +50 % sur les petits blocs. Sans lui,
ou avec `ARCHON_NATIVE=0`, ARCHON fonctionne en Python pur. Détails :
[`native/README.md`](native/README.md).

## Documentation

- [`docs/format-v2.rst`](docs/format-v2.rst) — spécification du format
- [`docs/range-index-v1.rst`](docs/range-index-v1.rst) — index de lecture partielle
- [`docs/http-api-v1.rst`](docs/http-api-v1.rst) — API HTTP (pour écrire un client)
- [`docs/cli.rst`](docs/cli.rst) — ligne de commande
- [`docs/integrations.rst`](docs/integrations.rst) — intégrations
- [`docs/evolutions-protocole.rst`](docs/evolutions-protocole.rst) — évolutions du protocole

## Tests

```sh
python -m pip install .
python -m unittest discover -s archon/tests -v
```

Les tests JavaScript s'exécutent automatiquement si Node.js 20+ est installé.

## Contribuer

Les contributions sont les bienvenues : corrections, performances du codec,
nouveaux clients, documentation. Lisez [CONTRIBUTING.md](CONTRIBUTING.md) —
une signature unique de l'[accord de contributeur (CLA)](CLA.md) est demandée
sur votre première pull request.

Failles de sécurité : voir [SECURITY.md](SECURITY.md), pas d'issue publique.

## Licence

[Apache License 2.0](LICENSE) — voir aussi [NOTICE](NOTICE).
