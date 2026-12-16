Évolutions du protocole ARCHON
==============================

Ce document répond à une question simple : **comment améliorer ARCHON**, son
format de compression, son protocole de transfert et sa ligne de commande ?
Il part de l'état actuel (version 2.5), en signale les limites mesurées et
propose des évolutions classées par priorité. Chaque proposition précise son
impact sur la compatibilité : le format v2 et l'API v1 sont stables
(``docs/format-v2.rst``, ``docs/http-api-v1.rst``). Une évolution passe donc
par un champ optionnel, une nouvelle route ou une nouvelle version, jamais par
un changement silencieux.

.. contents::
   :local:
   :depth: 2

État actuel
-----------

Points forts :

* compression **sans perte** par blocs indépendants (zstd, zlib ou lzma),
  avec somme de contrôle par bloc et empreinte finale de l'archive ;
* **vérification de bout en bout** : le client compresse et vérifie, le service
  revérifie avant de stocker, le client revérifie au téléchargement ;
* **lecture partielle** : un ``Range`` HTTP ne décompresse que les blocs utiles ;
* **direct** : des blocs produits au fil de l'eau, reprise après coupure ;
* blocs déjà compressés (vidéo, JPEG, zip) détectés et stockés bruts ;
* depuis 2.5, une **CLI au vocabulaire ARCHON** (``login``, ``store``,
  ``restore``, ``list``, ``transfer``, ``link``, profils ; voir ``docs/cli.rst``).
  Les noms de la 2.4, inspirés de Docker, restent acceptés jusqu'à la 3.0 ;
* depuis 2.5, des **espaces de stockage** dossiers, NAS ou buckets S3 (AWS,
  MinIO, Ceph, R2…) avec règles de routage, migration vérifiée et
  emplacements des bases choisis par la CLI, la console ou le code
  (``docs/stockage.rst``) ;
* depuis 2.5, la **connexion OpenID Connect** de la console (Keycloak,
  Authentik, Entra ID…) avec des administrateurs choisis par rôle, groupe ou
  e-mail (``docs/authentification.rst``) ;
* depuis 2.5, l'**intégration aux applications** web et mobiles : jetons
  limités, compression en arrière-plan, webhooks signés, SDK JavaScript et
  composants web personnalisables (``docs/integrations.rst``).

Limites constatées :

* aucune **déduplication** : envoyer deux fois le même fichier, ou une version
  légèrement modifiée, retransmet et restocke tout ;
* l'``ETag`` dépend de l'archive (empreinte du pied), pas du contenu : deux
  compressions du même fichier avec des réglages différents ont des ``ETag``
  différents ;
* un envoi interrompu est entièrement perdu. C'est sûr, puisque rien de
  partiel n'est stocké, mais coûteux pour les gros fichiers sur un réseau
  instable ;
* le service voit les données en clair : il n'y a pas de chiffrement de bout en bout ;
* la vérification prouve l'**intégrité**, pas la **provenance** : rien ne
  prouve qui a produit l'archive ;
* un dossier devient un TAR opaque : on ne peut ni lister ni extraire un seul
  membre à distance ;
* les petits fichiers structurés (JSON, journaux courts) se compressent mal
  isolément ;
* les médias déjà compressés ne gagnent rien (≈ 0 %), et aucune option ne
  l'annonce avant l'envoi.

Priorité 1 : ce qui change l'usage quotidien
--------------------------------------------

Empreinte de contenu et envoi idempotent
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

*Problème* : ``archon store`` retransmet un fichier déjà présent.

*Proposition* : calculer pendant la compression un ``content_digest``
(SHA-256 des données d'origine), l'écrire dans un champ optionnel du pied de
l'archive et le renvoyer dans ``inspect``/``list``. Avant d'envoyer, le client fait
un ``HEAD /v1/files/NOM`` avec ``If-None-Match: "sha256:…"`` ; une réponse
``304`` signifie « déjà à jour », et rien n'est transmis. ``archon store``
affiche alors ``Already up to date``.

*Compatibilité* : champ de pied optionnel, ignoré par les lecteurs v2 actuels.

Déduplication par blocs définis par le contenu
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

*Problème* : modifier un octet au début d'un fichier décale tous les blocs, si
bien qu'aucun bloc ne se réutilise.

*Proposition* : un découpage **défini par le contenu** (FastCDC : frontières
choisies par une empreinte glissante, blocs de 256 Kio à 8 Mio). Le service
range alors les blocs par empreinte (stockage adressé par le contenu) :

* ``store`` d'une nouvelle version : seuls les blocs inconnus sont envoyés
  (``POST /v2/blocks/missing`` avec la liste des empreintes) ;
* ``transfer`` entre services : seuls les blocs absents de la cible circulent ;
* l'espace stocké pour N versions d'un même fichier devient proche de la
  taille d'une version plus ses différences.

*Compatibilité* : nouveau ``chunking`` dans l'en-tête et stockage par blocs côté
service. Une archive « à plat » reste reconstructible pour les clients v2.
Cette évolution sert de base aux mises à jour delta et aux sauvegardes
incrémentales (voir plus bas).

Envois reprenables
~~~~~~~~~~~~~~~~~~

*Problème* : une coupure à 95 % d'un envoi de 20 Go oblige à tout recommencer.

*Proposition* : s'appuyer sur la structure en blocs. Le service conserve,
dans une zone temporaire, le préfixe de blocs **déjà vérifiés** d'un envoi
identifié (``POST /v1/uploads`` → identifiant, ``PATCH`` avec
``Upload-Offset``, protocole proche de *tus*). ``archon store`` reprend
automatiquement après une coupure. Rien n'est publié tant que le dernier bloc
et l'empreinte finale ne sont pas vérifiés, si bien que la garantie actuelle
est conservée.

*Compatibilité* : nouvelles routes ; l'envoi en une requête reste disponible.

Mode automatique selon le contenu
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

*Problème* : compresser une vidéo en mode ``boost`` coûte du temps CPU pour
un gain nul.

*Proposition* : ``-m auto`` (nouveau défaut de ``store``). Les signatures
connues (MP4, MKV/WebM, JPEG, PNG, zip, gzip, zstd, xz, 7z) sont stockées
directement. Le texte, le JSON et le SQL passent en ``ultra``, les binaires en
``balanced``. Avant l'envoi, ``store`` annonce « déjà compressé : stocké tel
quel ». Un sondage de quelques blocs estime aussi le ratio attendu
(``archon store --dry-run``).

*Compatibilité* : purement côté client.

Priorité 2 : sécurité et confiance
----------------------------------

Chiffrement côté client
~~~~~~~~~~~~~~~~~~~~~~~

*Proposition* : chiffrer chaque bloc **après** compression avec AES-256-GCM
ou ChaCha20-Poly1305. Le nonce est dérivé de l'index du bloc, et les données
associées contiennent l'en-tête, ce qui interdit de réordonner les blocs. La
clé provient d'une identité X25519 (style *age*) ou d'une phrase de passe
(Argon2id) : ``archon store --encrypt-to cle.pub``, puis ``archon restore
--identity cle``. Le service ne stocke que du chiffré. Il en vérifie
l'intégrité grâce aux étiquettes GCM, et peut toujours répondre aux
``Range`` sur l'archive.

*Limite assumée* : le service ne peut plus décompresser. Les liens ``link``
et le lecteur web demandent alors la clé dans le navigateur, via un fragment
d'URL ``#k=…`` qui n'est jamais envoyé au serveur.

Signatures et provenance
~~~~~~~~~~~~~~~~~~~~~~~~

*Proposition* : signer l'empreinte de l'archive avec ed25519 :
``archon store --sign cle``, puis ``archon verify --key cle.pub :NOM``. Les
signatures sont stockées à côté de l'archive (``/v1/files/NOM/signatures``),
comme ``docker trust`` ou *cosign*. Cela permet la distribution de logiciels,
l'archivage légal et la conservation de preuves (chaîne de traçabilité).

Rétention et immutabilité
~~~~~~~~~~~~~~~~~~~~~~~~~

*Proposition* : des politiques par compte. On peut interdire l'écrasement et
la suppression pendant N jours (stockage *WORM*), ou supprimer
automatiquement après N jours. ``archon prune --older-than 30d`` applique la
rétention côté client, comme ``docker system prune``.

Priorité 3 : gains de compression ciblés
----------------------------------------

Dictionnaires zstd entraînés
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Pour des milliers de petits documents semblables (JSON d'API, journaux,
messages), un dictionnaire entraîné donne souvent un gain de 2 à 5 fois
supérieur à zstd seul. Le flux serait le suivant :

#. ``archon dict train echantillons/* -o api.dict`` entraîne le dictionnaire ;
#. ``archon store --dict api.dict`` compresse avec lui ;
#. l'identifiant du dictionnaire est écrit dans l'en-tête de l'archive ;
#. le service stocke le dictionnaire une seule fois par compte.

Archives de dossiers navigables
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Il suffit d'ajouter un index des membres (chemin, taille, position dans le
TAR) au pied de l'archive. On pourrait alors lister les membres d'un dossier
stocké (``archon list site.tar/``) et extraire un seul fichier
(``archon restore site.tar --member css/app.css``) en ne téléchargeant que les
blocs qui le couvrent, grâce à la lecture partielle existante.

Mises à jour delta
~~~~~~~~~~~~~~~~~~

Avec la déduplication, ``archon restore`` d'une nouvelle version ne télécharge
que les blocs qui ont changé par rapport à une copie locale (``--base
ancienne-version``). C'est utile pour distribuer de gros binaires, des
modèles d'IA ou des jeux de données.

Priorité 4 : exploitation
-------------------------

* **Stockage objet** : livré en 2.5 pour S3 et compatibles
  (``docs/stockage.rst``). Restent WebDAV comme espace de stockage et le
  rangement de blocs dédupliqués, qui s'y prête naturellement.
* **Observabilité** : ``/metrics`` au format Prometheus (octets
  entrants/sortants, ratio, échecs de vérification, spectateurs), journaux
  JSON, et ``archon events`` comme ``docker events``.
* **Webhooks** : livrés en 2.5 pour les fichiers stockés ou supprimés et les
  tâches terminées ou en échec (``docs/integrations.rst``). Restent le début
  et la fin d'un direct.
* **Réparation** : des blocs de parité Reed-Solomon optionnels
  (``-m ultra --parity 5%``). ``archon verify`` *détecte* la corruption ;
  ``archon repair`` pourrait la *corriger*.
* **Transport** : envoi de blocs en parallèle sur plusieurs connexions, puis
  HTTP/2 ou HTTP/3 ; WebTransport pour le direct à faible latence.

Ligne de commande : prochaines commandes
----------------------------------------

=========================================  ======================================================
Proposition ARCHON                         Utilité
=========================================  ======================================================
``archon rename NOM NOUVEAU``              renommage côté serveur, sans retransfert
``archon history NOM``                     versions précédentes d'un fichier (avec déduplication)
``archon prune --older-than 30d``          rétention et nettoyage
``archon events``                          flux des envois, suppressions et directs
``archon channels --watch``                débits et ratios des canaux en direct, rafraîchis
``archon profile export/import``           partager une configuration (sans la clé)
``archon list --filter --format``          ``--filter size>1G``, ``--format '{name} {ratio}'``
``archon blocks NOM``                      liste des blocs, empreintes et codecs d'une archive
``archon store --dry-run``                 estimer ratio et durée avant d'envoyer
``archon repair NOM``                      corriger avec les blocs de parité (voir plus haut)
=========================================  ======================================================

Nouvelles utilisations rendues possibles
----------------------------------------

Les combinaisons ci-dessous fonctionnent déjà en partie (voir
``docs/cli.rst``, « Utilisations avancées ») et deviennent complètes avec les
évolutions proposées :

* **Sauvegarde incrémentale** façon *restic*/*borg* : déduplication et
  chiffrement côté client, plus ``verify`` périodique ;
* **Registre d'artefacts et de modèles** : ``store`` en CI, ``link`` pour la
  diffusion, signatures pour la provenance, delta pour les mises à jour ;
* **Versionnage de jeux de données** : ``history`` et déduplication, lecture
  partielle pour échantillonner sans tout télécharger ;
* **Télémétrie et IoT** : ``live publish`` depuis les capteurs, enregistrement
  continu (``--record``) et relecture de n'importe quelle plage ;
* **Archivage légal et preuves** : rétention WORM, signatures, vérifications
  planifiées et rapport ``verify --json`` ;
* **Diffusion de gros fichiers** : liens signés, ``Range`` pour la lecture
  vidéo et la reprise de téléchargement, réplication entre services avec
  ``transfer``.
* **Espaces clients et plateformes de médias** (possible dès 2.5) : un jeton
  par utilisateur, envoi direct depuis le navigateur ou le mobile,
  compression en arrière-plan, lecteur au style de l'application, webhooks
  pour lancer les traitements (vignettes, modération, facturation) ;
  l'envoi reprenable et la déduplication compléteront ce scénario.

Ordre de réalisation conseillé
------------------------------

#. Empreinte de contenu et envoi idempotent : petit changement, gain immédiat
   pour les sauvegardes répétées.
#. Mode automatique et ``--dry-run`` : évite les attentes inutiles sur les médias.
#. Envois reprenables : fiabilité sur les réseaux réels.
#. Découpage défini par le contenu et déduplication : socle de ``history``,
   des deltas et des sauvegardes incrémentales.
#. Chiffrement côté client, puis signatures.
#. Dictionnaires, archives navigables, métriques, réparation.
