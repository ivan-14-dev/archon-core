# archon-native — codec natif (Rust) d'ARCHON

Le travail par bloc du format ARCHON v2, en Rust : encodage zstd, test
d'incompressibilité, SHA-256, et décodage vérifié strict des blocs `raw`, `zlib`
et `zstd`. Le module Python `archon_native` (PyO3, ABI stable, Python 3.11+)
est utilisé automatiquement par ARCHON s'il est installé.

```sh
pip install "archon-core[native]"      # ou, depuis ce dépôt :
pip install ./native .
archon edition                          # « Native codec: archon-native 2.6.0 (zstd 1.6.0; …) »
ARCHON_NATIVE=0 archon …                # forcer le Python pur
```

## Garanties

- **Mêmes archives.** Les blocs zstd sont identiques à l'octet près à ceux du
  Python quand les deux utilisent la même version de libzstd (1.6.0 ici).
  zlib et lzma restent encodés en Python : le zlib de CPython (souvent zlib-ng)
  et celui de Rust produisent des flux valides mais différents, et une archive
  ne doit pas dépendre de la présence du module natif.
- **Mêmes refus.** Le décodage reprend exactement les contrôles de
  `archon/core/entropy_coder.py` : SHA-256 d'abord, trame zstd parcourue en
  entier (une seule trame, taille de contenu exacte, fenêtre ≤ 8 Mio, ni
  dictionnaire ni checksum, aucun octet en trop), zlib terminé et sans reste,
  limites de 8 Mio. Les messages d'erreur sont les mêmes.
- **Vérifié par fuzzing différentiel** (`archon/tests/test_native.py`) : des
  blocs altérés au hasard reçoivent le même verdict des deux implémentations
  (`ARCHON_FUZZ_ITERATIONS=20000` pour une campagne plus longue).
- **Sans le GIL.** Chaque appel relâche le verrou de Python pendant la
  compression, le hachage et le décodage ; les contextes zstd sont réutilisés
  par thread.

## Mesures (64 Mio, moitié texte, moitié aléatoire, 2 cœurs, zstd « fast »)

Meilleur de deux séries ; la machine de mesure varie d'environ ±15 %.

| Chemin | Blocs | Python | Natif |
| --- | --- | --- | --- |
| API en flux (`archon.codec`), compression | 64 Kio | 656 Mo/s | 947 Mo/s (+44 %) |
| API en flux, décompression | 64 Kio | 639 Mo/s | 979 Mo/s (+53 %) |
| Moteur du CLI, compression | 64 Kio | 514 Mo/s | 637 Mo/s (+24 %) |
| Moteur du CLI, décompression | 64 Kio | 513 Mo/s | 592 Mo/s (+15 %) |
| API en flux / moteur | 1 Mio | ≈ 1,2–1,9 Go/s | égalité |

Avec de gros blocs, le temps est déjà passé dans du code C (libzstd, SHA-256
d'OpenSSL) : le gain vient des petits blocs (direct, messages, API).

## Développement

```sh
cargo test --manifest-path native/Cargo.toml       # tests Rust
pip install maturin && maturin develop -m native/Cargo.toml --release
python -m unittest archon.tests.test_native -v
```

`src/codec.rs` ne dépend pas de Python : c'est la base des futures liaisons
WebAssembly (navigateur) et Kotlin (mobile). `src/lib.rs` contient les liaisons
PyO3.
