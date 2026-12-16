Ligne de commande : le vocabulaire ARCHON
=========================================

Un service ARCHON est un coffre d'archives vérifiables. La ligne de commande
suit ce modèle : on y **stocke** des fichiers compressés ici (``store``), on
les **restaure** après avoir vérifié chaque bloc (``restore``), on les liste,
on les **transfère** d'un service à l'autre sans recompression et on crée des
**liens** signés. Chaque service est enregistré dans un **profil** (URL, clé,
certificat). La logique ressemble à celle d'un registre (Docker, Git…), mais
les noms décrivent ce que fait ARCHON : compresser, vérifier, restaurer.

.. code-block:: sh

   archon login https://archon.example.com                      # vérifie l'accès, crée le profil
   archon store rapport.pdf                                     # compressé ici, vérifié là-bas
   archon list                                                  # NAME SIZE STORED RATIO …
   archon restore rapport.pdf -o ~/Documents/                   # vérifié ici, écrit atomiquement
   archon link rapport.pdf --ttl 1d                             # lien signé sans identifiants
   archon delete rapport.pdf

Les commandes ``archon remote …`` et ``archon live …`` restent disponibles et
utilisent les mêmes profils.

Vue d'ensemble
--------------

=============================================  =========================================================
Commande                                       Rôle
=============================================  =========================================================
``archon login URL`` / ``logout [PROFIL]``     vérifier l'accès et mémoriser le service / oublier la clé
``archon profile list|add|use|remove``         gérer plusieurs services (dev, prod, sauvegarde…)
``archon profile show|inspect``                profil utilisé, détail en JSON (clé masquée)
``archon store FICHIER [NOM]``                 compresser ici et stocker sur le service
``archon restore NOM [-o DEST]``               récupérer, vérifier chaque bloc, restaurer
``archon list [MOTIFS…]``                      lister (``-q``, ``-s size|time|ratio``, ``--json``)
``archon delete NOM… [-f]``                    supprimer
``archon transfer SRC DEST``                   machine ↔ service, service → service sans recompression
``archon link NOM --ttl 1d``                   lien signé, lecteur web avec ``--player``
``archon usage``                               espace d'origine, stocké, économisé, quota
``archon status``                              version, modes, codecs, limites du service
``archon version``                             versions du client et du serveur
``archon channels``                            canaux en direct : spectateurs, débits, ratio
``archon inspect FICHIER|:NOM``                détail d'une archive locale ou stockée
``archon verify ARCHIVE|:NOM…``                contrôle d'intégrité complet (code de sortie)
``archon compress`` / ``archon decompress``    archive locale, sans service
``archon extract ARCHIVE… [-o DEST]``          extraire zip, rar, 7z, tar.gz… (``-l`` lister, ``-t`` tester)
``archon convert ARCHIVE…``                    réempaqueter un zip, rar, 7z… en fichier ARCHON
``archon live publish|watch NOM``              diffuser ou suivre un flux pendant sa production
``archon token create|list|revoke``            jetons d'intégration pour applications web et mobiles
``archon jobs [list|show|wait|cancel]``        envois compressés en arrière-plan (``store --background``)
``archon completion bash|zsh|fish``            complétion (noms distants et profils compris)
=============================================  =========================================================

Noms d'ARCHON 2.4
~~~~~~~~~~~~~~~~~

ARCHON 2.4 empruntait les noms de Docker pour expliquer la logique. Depuis la
2.5, les commandes portent leurs propres noms ; les anciens restent acceptés,
masqués, avec un avertissement sur stderr, jusqu'à ARCHON 3.0.

==================  ==================  =====================================
2.4 (dépréciée)     2.5                 Remarque
==================  ==================  =====================================
``push``            ``store``
``pull``            ``restore``
``ls``              ``list``
``rm``              ``delete``
``cp``              ``transfer``
``share``           ``link``
``df``              ``usage``
``info``            ``status``          ``--json`` donne aussi ``profile``
``ps``              ``channels``
``context …``       ``profile …``       ``ls``→``list``, ``create``→``add``, ``rm``→``remove``
``-c/--context``    ``-p/--profile``    ``ARCHON_CONTEXT`` → ``ARCHON_PROFILE``
==================  ==================  =====================================

Profils : plusieurs services, une seule commande
------------------------------------------------

Un *profil* associe un nom à une URL, une clé d'API et éventuellement un
certificat d'autorité (``ca.pem`` d'un service HTTPS auto-signé).

.. code-block:: sh

   archon login https://archon.example.com --name prod            # demande la clé si nécessaire
   echo "$CLE" | archon login backup.lan:8443 --api-key-stdin --ca-file ca.pem --name backup
   archon profile add lab --url http://10.0.0.5:8080               # sans contacter le service
   archon profile list                                             # * marque le profil utilisé
   archon profile use prod
   archon -p backup list                                           # un autre service, ponctuellement
   archon profile inspect prod                                     # JSON, clé masquée
   archon logout prod                                              # oublie la clé, garde l'URL
   archon profile remove lab

``login`` vérifie l'accès (``GET /v1/account``) avant d'enregistrer quoi que ce
soit. Sans ``--api-key-stdin``, la clé est demandée sans écho si le service
l'exige. ``--api-key`` sur la ligne de commande fonctionne aussi, mais elle
reste visible dans l'historique du shell ; un avertissement le rappelle. Une
URL sans schéma reçoit ``https://``, sauf ``localhost``/``127.0.0.1``/``::1``
qui reçoivent ``http://``.

Les profils sont enregistrés dans ``contexts.json`` (nom conservé depuis la
2.4, droits ``0600``), dans le dossier de configuration de l'utilisateur :

* Linux : ``~/.config/archon/contexts.json`` ;
* macOS : ``~/Library/Application Support/archon/contexts.json`` ;
* Windows : ``%APPDATA%\archon\contexts.json``.

``ARCHON_CLIENT_CONFIG`` choisit un autre fichier, par exemple un fichier par
projet ou un fichier temporaire en CI. (``ARCHON_CONFIG`` reste le fichier de
configuration du *service*.)

Ordre de résolution
~~~~~~~~~~~~~~~~~~~

Chaque commande choisit son service dans cet ordre ; la première source
présente l'emporte :

#. ``--url`` (clé et CA : ``--api-key``/``--ca-file``, sinon ``ARCHON_API_KEY``/``ARCHON_CA_FILE``) ;
#. ``-p/--profile NOM`` ;
#. la variable ``ARCHON_URL`` (avec ``ARCHON_API_KEY``/``ARCHON_CA_FILE``) ;
#. la variable ``ARCHON_PROFILE`` (ou ``ARCHON_CONTEXT``, nom 2.4) ;
#. le profil courant (``archon profile use``) ;
#. le profil ``default`` : ``http://127.0.0.1:8080``.

Un profil enregistré utilise **sa propre** clé : ``ARCHON_API_KEY`` n'est
jamais envoyée au service d'un profil, ce qui évite de transmettre la clé
d'un serveur à un autre. Seules les options explicites ``--api-key`` et
``--ca-file`` la remplacent. Si ``ARCHON_URL`` est définie, elle masque le
profil courant ; ``archon profile list`` affiche alors un avertissement.

Les anciens scripts restent valables :

.. code-block:: sh

   export ARCHON_URL=https://archon.example.com ARCHON_API_KEY=ark_…
   archon remote upload video.mp4        # toujours accepté
   archon store video.mp4                # même effet, sortie lisible

Fichiers distants : ``:NOM`` et ``PROFIL:NOM``
----------------------------------------------

``transfer``, ``verify`` et ``inspect`` acceptent des références distantes :

* ``:NOM`` désigne un fichier du service sélectionné ;
* ``PROFIL:NOM`` désigne un fichier d'un profil enregistré ;
* un ``NOM`` vide (``prod:``) reprend le nom de la source ;
* ``-`` désigne stdin ou stdout.

Les noms stockés ne peuvent pas contenir ``/ \ < > : " | ? *``, et un nom de
profil compte au moins deux caractères. ``C:\data\a.txt`` ou ``./a:b`` restent
donc des chemins locaux. Seul un préfixe qui correspond à un profil existant
est interprété comme distant.

Référence des commandes
-----------------------

``store SOURCE [NOM]``
   Compresse ``SOURCE`` localement puis la stocke. ``SOURCE`` est un fichier,
   un dossier (stocké en ``DOSSIER.tar``) ou ``-`` (stdin, ``NOM`` obligatoire).
   Une archive ``.archon`` est vérifiée par le service et stockée telle quelle.
   Options : ``-m fast|balanced|ultra|boost``, ``--codec``, ``--server-side``
   (le service compresse), ``-b/--background`` (envoi brut, réponse
   immédiate, le service compresse ensuite : voir ``jobs``),
   ``-n/--no-clobber`` (échoue si le nom existe), ``--workers``,
   ``--progress``, ``--json``.

``restore NOM``
   Récupère l'archive, vérifie chaque bloc localement et écrit le résultat de
   façon atomique (``./NOM`` par défaut). ``-o DOSSIER/`` ou ``-o FICHIER`` ;
   ``-o -`` écrit sur stdout, pour les tubes. ``--server-side`` laisse le
   service décompresser.

``list [MOTIFS…]``
   Liste les fichiers : nom, taille, taille stockée, ratio, blocs, date.
   Les motifs sont des jokers (``'*.mp4'``). ``-q`` n'affiche que les noms,
   ``-s size|time|ratio`` trie, ``--json`` produit la réponse complète.

``delete NOM…``
   Supprime et affiche chaque nom supprimé. ``-f`` ignore les fichiers absents.
   Le code de sortie vaut 1 si une suppression a échoué.

``transfer SOURCE DESTINATION``
   Transfère dans les trois sens. Entre deux services, l'archive est copiée
   **telle quelle**, sans recompression, et le service cible la vérifie.

   .. code-block:: sh

      archon transfer rapport.pdf :                # stocké sous le nom rapport.pdf
      archon transfer prod:rapport.pdf ./          # restauration vérifiée
      archon transfer prod:base.sql backup:        # de service à service
      archon transfer :notes.txt -                 # vers stdout

``link NOM``
   Affiche un lien signé, utilisable sans identifiants jusqu'à son expiration.
   ``--ttl`` accepte des secondes ou ``30m``, ``12h``, ``7d`` (7 jours au plus).
   ``--player`` donne le lien du lecteur web, ``--json`` donne tous les chemins.

``usage`` / ``status`` / ``version``
   Respectivement : l'espace (taille d'origine, stockée, économisée, quota),
   la description du service (modes, codecs, limites, direct), et les versions
   du client et du serveur. Tous acceptent ``--json``.

``channels``
   Liste les canaux en direct : spectateurs, débit d'entrée, ratio, âge
   (édition ``live`` ou ``full``).

``verify CIBLE…``
   Contrôle complet : sommes de chaque bloc et empreinte de l'archive. Une
   cible est une archive locale, ``-`` ou un fichier stocké (``:NOM``), que son
   service vérifie entièrement. Le code de sortie vaut 1 si une cible échoue ;
   ``-q`` supprime toute sortie, ce qui convient à cron et à la CI.

``token create|list|revoke``
   Jetons d'intégration (``atk_…``) : des droits courts et limités à donner à
   un navigateur, une application mobile ou un partenaire, sans leur confier
   la clé d'API. ``create`` imprime le jeton sur stdout ; options ``-s/--scope
   upload|read|list|delete|share`` (répétable), ``--ttl 15m``, ``--name
   'user-42-*'``, ``--media 'video/*'``, ``--max-size 2G``, ``--processing
   inline|background|client``, ``-m``, ``--codec``, ``--origin URL``,
   ``--label`` ; administrateurs : ``--account``, ``--webhook URL``. ``list``
   (``-a``, ``--active``, ``-q``, ``--json``) affiche les jetons émis et leur
   état ; ``revoke`` accepte des identifiants ``tok_…`` ou les jetons eux-mêmes.

   .. code-block:: sh

      TOKEN=$(archon token create --name 'user-42-*' --media 'video/*' --ttl 15m)
      curl -T clip.mp4 -H "Authorization: Bearer $TOKEN" "$ARCHON_URL/v1/files/user-42-clip.mp4?background=1"
      archon token revoke "$TOKEN"

``jobs [list|show|wait|cancel]``
   Envois en arrière-plan (``store --background``, applications avec
   ``?background=1``). ``archon jobs`` seul affiche la liste ; ``jobs list``
   la filtre (``--status``, ``-a`` pour tous les comptes, ``-q`` pour les
   seuls identifiants, ``--json``). ``show ID`` donne le détail JSON, ``wait ID…`` attend
   la fin (``--timeout`` ; code de sortie 1 si une tâche échoue), ``cancel
   ID…`` annule une tâche en attente ou en cours, ou oublie une tâche terminée.

   .. code-block:: sh

      archon store film.mkv --background && archon jobs
      archon jobs wait $(archon jobs list --status queued -q)

   Détails, webhooks et SDK : ``docs/integrations.rst``.

``completion bash|zsh|fish``
   Imprime le script de complétion. Les noms de fichiers distants, les
   profils et les références ``PROFIL:NOM`` sont complétés.

   .. code-block:: sh

      echo 'source <(archon completion bash)' >> ~/.bashrc
      echo 'source <(archon completion zsh)'  >> ~/.zshrc
      archon completion fish > ~/.config/fish/completions/archon.fish

   Bash coupe les mots sur ``:`` : la complétion de ``prod:nom`` y est moins
   précise qu'avec zsh ou fish.

Archives d'autres outils (zip, rar, 7z…)
----------------------------------------

Depuis la 2.6, ARCHON ouvre aussi les archives créées par d'autres logiciels.
Le format est reconnu par le contenu du fichier, pas par son extension.

.. code-block:: sh

   archon extract photos.zip                         # → photos/ à côté de l'archive
   archon extract film.part1.rar -o ~/Vidéos/        # volumes : n'importe lequel du jeu
   archon extract -l sauvegarde.7z                   # lister sans rien écrire (* = chiffré)
   archon extract -t *.tar.gz                        # tout lire et vérifier, rien écrire
   archon extract secret.7z -p "$MOT_DE_PASSE"        # ou ARCHON_ARCHIVE_PASSWORD
   archon extract --json lot/*.zip                   # un tableau JSON, un objet par archive
   archon extract --backends                         # ce que cette installation sait ouvrir
   archon convert projets.rar -m ultra               # → projets.tar.archon (l'original reste)
   archon decompress photos.zip                      # même effet que extract, avec une note

Règles d'écriture :

* une seule entrée à la racine de l'archive est écrite telle quelle dans la
  destination ; plusieurs entrées sont regroupées dans un dossier au nom de
  l'archive (``photos.zip`` → ``photos/``) ;
* un nom déjà pris n'est jamais écrasé : le résultat devient ``nom (1)``.
  ``--overwrite`` remplace un *fichier* du même nom, jamais un dossier ;
* l'extraction se fait dans un dossier temporaire de la destination, puis
  le résultat est publié d'un coup : une erreur ne laisse rien derrière elle ;
* les chemins qui sortent de la destination (``../``, chemins absolus,
  lecteurs Windows), les liens qui pointent hors de la destination, les
  fichiers spéciaux et les bits setuid sont refusés ou ignorés.

Sur un terminal, le mot de passe d'une archive chiffrée est demandé sans
écho (trois essais). Dans un script, utilisez ``-p`` ou
``ARCHON_ARCHIVE_PASSWORD`` ; sans mot de passe, la commande échoue avec le
code ``1``. Les autres archives de la liste sont traitées quand même.

ARCHON essaie plusieurs moteurs, dans cet ordre :

======================  =================================================================
Moteur                  Formats
======================  =================================================================
``python``              intégré partout : zip (ZipCrypto), tar, gz, bz2, xz, lzma, zst
                        (Python 3.14 ou ``backports.zstd``), 7z (LZMA, LZMA2, Deflate,
                        BZip2, filtres BCJ et Delta ; ni PPMd, ni 7z chiffré)
``libarchive``          rar 4 et 5, zip AES, 7z PPMd/ARM64, cab, iso, xar, cpio, ar,
                        lha, Z, lz4… Fournie par macOS et Windows 10+ ; sous Linux :
                        ``libarchive13t64`` ou ``libarchive`` (présente avec ``bsdtar``)
``7z``, ``unrar``       rar et 7z **chiffrés**, certains jeux de volumes rar 5 :
                        ``apt install 7zip unrar`` (Debian, Ubuntu, Kali),
                        ``pacman -S 7zip unrar`` (Arch), ``brew install sevenzip``,
                        ``winget install 7zip.7zip``
``unar``, ``bsdtar``    derniers recours s'ils sont installés
======================  =================================================================

Archives en plusieurs volumes : donnez n'importe lequel (``film.part2.rar``,
``film.r00``, ``sauvegarde.7z.003``…), ARCHON retrouve les autres dans le même
dossier. Les ``.7z.001``/``.zip.001`` découpés n'ont besoin d'aucun outil. Un
volume manquant est une erreur : jamais un fichier tronqué.

La console web ne décompresse pas ces archives : elle stocke des fichiers
ARCHON. Le bureau et la ligne de commande le font.

Options et variables communes
-----------------------------

=========================  ==========================================================================
Option / variable          Effet
=========================  ==========================================================================
``-p, --profile``          profil pour cette commande (``ARCHON_PROFILE``)
``--url``                  URL directe, prioritaire sur les profils (``ARCHON_URL``)
``--api-key``              clé d'API (``ARCHON_API_KEY`` avec ``--url``/``ARCHON_URL``)
``--ca-file``              CA supplémentaire pour HTTPS (``ARCHON_CA_FILE``)
``--json``                 sortie JSON stable pour les scripts
``-q, --quiet``            noms seuls (``list``, ``channels``, ``profile list``) ; aucune sortie (``verify``)
``--progress``             progression, débit et ETA sur stderr (par défaut si stderr est un terminal)
``--workers N``            fils de compression/vérification locaux (``ARCHON_MAX_THREADS``)
``ARCHON_CLIENT_CONFIG``   fichier des profils
=========================  ==========================================================================

Codes de sortie : ``0`` succès, ``1`` erreur (service injoignable, HTTP 4xx/5xx,
vérification échouée), ``2`` usage incorrect. Les messages vont sur stderr,
stdout ne contient que les données ou le résultat demandé.

Utilisations avancées
---------------------

Sauvegarde de base de données en flux
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Le dump n'est jamais écrit sur disque : il est compressé à la volée et chaque
bloc est vérifié par le service.

.. code-block:: sh

   pg_dump boutique | archon store - "boutique-$(date +%F).sql" -m ultra
   archon restore boutique-2026-01-31.sql -o - | psql boutique      # restauration
   mysqldump --single-transaction crm | archon -p backup store - crm.sql

Sauvegarde planifiée avec contrôle d'intégrité
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: sh

   # /etc/cron.daily/archon-backup
   set -e
   export ARCHON_CLIENT_CONFIG=/etc/archon/contexts.json
   tar -C /srv -c www | archon -p backup store - "www-$(date +%F).tar" -m boost
   archon -p backup verify -q ":www-$(date +%F).tar" || logger -p user.err "sauvegarde www corrompue"
   archon -p backup list --json | jq -r '.files[] | select(.modified < (now - 30*86400)) | .name' \
       | xargs -r archon -p backup delete                            # rétention 30 jours

Surveillance de la corruption silencieuse
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Chaque bloc porte une somme de contrôle : ``verify`` détecte un disque qui
s'abîme (*bit rot*) avant qu'une restauration ne soit nécessaire.

.. code-block:: sh

   archon list -q | sed 's/^/:/' | xargs archon verify    # tout le service, code 1 si un fichier est abîmé
   find /archives -name '*.archon' -print0 | xargs -0 archon verify -q

Volumes Docker
~~~~~~~~~~~~~~

.. code-block:: sh

   docker run --rm -v donnees:/v alpine tar -C /v -c . | archon store - donnees-volume.tar
   archon restore donnees-volume.tar -o - | docker run --rm -i -v donnees:/v alpine tar -C /v -x

Réplication entre services (plan de reprise)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Entre deux services, ``transfer`` copie l'archive déjà compressée : rien n'est
recompressé et la cible vérifie tout avant de stocker.

.. code-block:: sh

   for nom in $(archon -p prod list -q); do archon transfer "prod:$nom" backup: -n || true; done

Artefacts de CI/CD
~~~~~~~~~~~~~~~~~~

.. code-block:: yaml

   # GitHub Actions (GitLab CI : même principe)
   - run: pip install https://github.com/baysiva/archon-releases/releases/download/v2.6.0/archon_transfer-2.6.0-py3-none-any.whl
   - run: echo "$ARCHON_KEY" | archon login "$ARCHON_URL" --api-key-stdin --name ci
     env: { ARCHON_KEY: "${{ secrets.ARCHON_KEY }}", ARCHON_URL: "${{ vars.ARCHON_URL }}" }
   - run: archon store dist/ "app-${GITHUB_SHA}.tar" -m ultra
   - run: echo "Téléchargement : $(archon link app-${GITHUB_SHA}.tar --ttl 7d)" >> "$GITHUB_STEP_SUMMARY"

Partage temporaire de fichiers lourds
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: sh

   archon store video-reunion.mp4 && archon link video-reunion.mp4 --ttl 1d --player
   archon link jeu-de-donnees.csv --ttl 12h | qrencode -t ansiutf8     # lien en QR code

Le destinataire n'a besoin ni de compte ni d'ARCHON : le lien sert le contenu
décompressé, avec les requêtes ``Range`` (lecture vidéo avec recherche).

Journaux, capteurs et caméras en direct
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: sh

   journalctl -f -o json | archon live publish journal.jsonl - --record   # diffusé et archivé
   archon live watch journal.jsonl | jq 'select(.PRIORITY <= "3")'         # alertes en temps réel
   ffmpeg -f v4l2 -i /dev/video0 -c:v libvpx -f webm - | archon live publish camera.webm
   archon channels                                                         # spectateurs, débits

Un spectateur qui arrive en retard reçoit le dernier point d'entrée ; une
déconnexion est reprise automatiquement (``--no-reconnect`` pour l'éviter).

Lecture partielle d'énormes fichiers
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Seuls les blocs couvrant la plage demandée sont décompressés :

.. code-block:: sh

   curl -s -H "Authorization: Bearer $CLE" -r 1000000-1000999 "$URL/v1/files/journal.log"

.. code-block:: python

   from archon.client import ArchonClient
   ArchonClient(url, api_key=cle).read("journal.log", 1_000_000, 1_001_000)

Tubes réseau sans service
~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: sh

   tar -C projet -c . | archon compress - | ssh serveur 'archon decompress - -o - | tar -C projet -x'

Scripts et tableaux de bord
~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: sh

   archon list --json | jq '.files[] | select(.size > 1e9) | .name'      # fichiers de plus de 1 Go
   archon -p prod usage --json | jq .quota_used                           # alerte de quota
   archon list -s ratio | head                                            # ce qui se compresse le mieux

Administrer un service
----------------------

``archon service …`` lance et administre le service lui-même (sur la machine
qui l'héberge) :

.. code-block:: sh

   archon service run --storage /srv/archon --auth api-keys --admin alice      # clés, alice administratrice
   archon service add-key alice --storage /srv/archon                          # affiche la clé une seule fois
   ARCHON_OIDC_CLIENT_SECRET=… archon service run --storage /srv/archon \
     --auth oidc --oidc-issuer https://sso.example.com/realms/entreprise \
     --oidc-client-id archon --admin-role archon-admin --console-access admins
   archon service audit --storage /srv/archon -n 100                           # journal de sécurité
   archon service audit --storage /srv/archon --event login_refused --json

``--auth oidc`` relie la console au fournisseur d'identité de l'organisation
(Keycloak, Authentik, Entra ID, Google, Auth0…) ; ``--admin``,
``--admin-role`` et ``--admin-group`` choisissent les administrateurs et
``--console-access admins`` leur réserve la console. Avec un jeton d'accès du
fournisseur à la place d'une clé, la CLI fonctionne sans changement
(``ARCHON_API_KEY="$TOKEN" archon list``). Détails :
``docs/authentification.rst``.

``archon service storage …`` choisit où vont les archives (dossiers, NAS,
stockage d'objets S3 : AWS, MinIO, Ceph, Garage, Scaleway, OVHcloud, R2…) et
où le service range ses bases de données. Un service en marche applique les
changements d'espaces et de règles sans redémarrer :

.. code-block:: sh

   archon service storage add medias "s3://archon-medias?endpoint=https://minio.example.com:9000" \
     --create-bucket --default --storage /srv/archon        # testé avant d'être enregistré
   archon service storage route add medias --media "video/*" --storage /srv/archon
   archon service storage migrate --apply --storage /srv/archon    # replace les fichiers existants
   archon service storage paths --audit-file /var/log/archon/audit.jsonl --storage /srv/archon
   archon service storage show --storage /srv/archon
   archon service run --store "s3://archon-medias?endpoint=…" --state-dir /var/lib/archon

La console web propose les mêmes réglages (*Administration › Stockage*).
Détails : ``docs/stockage.rst``.

Pour les applications qui intègrent ARCHON, ``archon service run`` règle les
jetons et la compression en arrière-plan :

.. code-block:: sh

   ARCHON_WEBHOOK_SECRET=… archon service run --storage /srv/archon --auth api-keys \
     --cors https://app.example.com \
     --webhook-url https://app.example.com/webhooks/archon \
     --job-workers 4 --max-token-seconds 86400 --jobs-dir /var/spool/archon

Détails : ``docs/integrations.rst`` et ``exemples/integration/``.

Choisir le bon mode
-------------------

* ``fast`` : sauvegardes fréquentes, journaux, tubes réseau ;
* ``balanced`` (défaut) : usage général ;
* ``ultra`` : artefacts et dumps conservés longtemps ;
* ``boost`` : archivage froid, la plus petite taille (lzma, lent).

Une vidéo, une image JPEG ou une archive zip est déjà compressée : ARCHON le
détecte et stocke ces blocs bruts. Le gain y reste proche de 0 %, quel que soit
le mode ; l'intérêt est alors la vérification, la lecture partielle et le
partage, pas la taille.

Voir aussi : ``docs/evolutions-protocole.rst`` (feuille de route du protocole),
``docs/http-api-v1.rst`` (API HTTP), ``docs/authentification.rst``
(comptes, administrateurs, SSO) et ``docs/stockage.rst`` (espaces de
stockage, S3, emplacements des bases).
