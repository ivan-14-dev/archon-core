# Contribuer à archon-core

Merci de votre intérêt ! Ce dépôt contient le cœur open source d'ARCHON :
format, codec, ligne de commande, décodeur JavaScript et SDK web.

## Avant de commencer

- **Bug** : ouvrez une issue avec la version (`archon --version`), le système,
  la commande exacte et, si possible, un fichier qui reproduit le problème.
- **Fonctionnalité ou changement du format** : ouvrez d'abord une issue pour en
  discuter. Le format ARCHON v2 est stable : toute évolution doit rester
  lisible par les décodeurs existants (voir `docs/evolutions-protocole.rst`).
- **Faille de sécurité** : ne publiez rien, suivez [SECURITY.md](SECURITY.md).

## Développer

```sh
git clone https://github.com/<vous>/archon-core
cd archon-core
python -m venv .venv && . .venv/bin/activate
python -m pip install -e .
python -m unittest discover -s archon/tests -v
```

Node.js 20+ active les tests du décodeur JavaScript.

Règles :

- Une pull request = un sujet. Ajoutez un test qui échoue sans votre correction.
- Tous les tests doivent passer sous Linux et Windows, Python 3.11 à 3.14 (la CI
  le vérifie).
- Pas de nouvelle dépendance sans discussion préalable.
- Un changement visible (CLI, API Python, format) met à jour `docs/` et le README.
- Messages de commit au format `type(portée): résumé`, par exemple
  `fix(codec): ...`, `feat(cli): ...`, `docs: ...`.

## Accord de contributeur (CLA)

Avant la fusion de votre première pull request, vous devez signer
l'[accord de licence de contributeur](CLA.md). Vous gardez vos droits d'auteur ;
vous accordez au mainteneur une licence qui lui permet d'utiliser votre
contribution dans archon-core et dans les éditions complètes d'ARCHON, y
compris sous d'autres licences.

La signature se fait sur GitHub, une seule fois : un robot commente votre pull
request ; publiez alors le commentaire

```
I have read the CLA Document and I hereby sign the CLA
```

Elle couvre toutes vos contributions futures. Si vous contribuez dans le
cadre de votre travail, vérifiez d'abord que votre employeur l'autorise.

## Licence des contributions

archon-core est publié sous [Apache License 2.0](LICENSE). Le CLA permet en
plus au mainteneur de réutiliser les contributions dans les éditions
propriétaires d'ARCHON.

## Comment le dépôt est maintenu

archon-core est synchronisé avec le dépôt de développement d'ARCHON. Les pull
requests sont revues et fusionnées ici ; le mainteneur reporte ensuite les
changements dans les éditions complètes. Il peut arriver qu'un commit du
mainteneur arrive en bloc (« sync ») : c'est normal.
