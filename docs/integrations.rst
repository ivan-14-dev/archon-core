Intégrer ARCHON dans une application
====================================

Une application (site web, application mobile, backend) peut confier ses
fichiers à ARCHON : ses utilisateurs **envoient** directement leurs fichiers
au service, qui les **compresse** (pendant l'envoi, en arrière-plan, ou bien
c'est le navigateur qui compresse), puis les **listent** et les **lisent**
(vidéo, audio, image, PDF) dans l'interface de l'application, avec son style.

Quatre briques :

* les **jetons d'intégration** (``atk_…``) : des droits courts et limités que
  le backend de l'application donne au navigateur ou au mobile ;
* les **tâches** (``/v1/jobs``) : la compression en arrière-plan ;
* les **webhooks** signés : le service prévient l'application ;
* le **SDK web** (``/sdk/``, paquet ``@archon/sdk``) : un client JavaScript et
  des composants ``<archon-uploader>``, ``<archon-files>``, ``<archon-player>``.

Tout passe par l'API HTTP (``docs/http-api-v1.rst``, ``GET /v1/openapi.json``) :
tous les langages s'en servent. Des exemples complets et testés se trouvent
dans ``exemples/integration/`` (web, Node.js, Python, Java, Go, PHP, Ruby,
Rust, C#, C++, Flutter, React Native, Swift, Kotlin).

Démarrage rapide
----------------

.. code-block:: sh

   # Le service : clés d'API, page autorisée, webhooks signés
   archon service add-key mon-app --storage /srv/archon      # clé ark_… (une seule fois)
   export ARCHON_WEBHOOK_SECRET=$(openssl rand -hex 32)
   archon service run --auth api-keys --storage /srv/archon \
     --cors https://app.example.com \
     --webhook-url https://app.example.com/webhooks/archon

   # Le backend de l'application crée un jeton pour l'utilisateur 42
   export ARCHON_URL=https://archon.example.com ARCHON_API_KEY=ark_…
   TOKEN=$(archon token create --name 'user-42-*' --media 'video/*' \
     -s upload -s read -s list --max-size 2G --processing background --ttl 15m)

   # Le navigateur ou le mobile envoie avec ce jeton : réponse 202 immédiate
   curl -T clip.mp4 -H "Authorization: Bearer $TOKEN" \
     "$ARCHON_URL/v1/files/user-42-clip.mp4?background=1"
   # … et lit le fichier, avec avance rapide (plages HTTP)
   #   <video src="https://archon.example.com/v1/files/user-42-clip.mp4?token=atk_…">

Jetons d'intégration
--------------------

La clé d'API (ou la session d'un administrateur) reste sur le serveur de
l'application. Pour chaque utilisateur, ce serveur demande un jeton
(``POST /v1/tokens``, ``archon token create``, ``ArchonClient.create_token``,
``createToken`` en JavaScript) et le transmet à la page ou à l'application
mobile. Le jeton ne vaut que pour un compte, ce qu'il liste, et jusqu'à son
expiration.

=============== ============================ ===================================================
Option (JSON)   Ligne de commande            Effet
=============== ============================ ===================================================
``scopes``      ``-s/--scope`` (répétable)   ``upload``, ``read``, ``list``, ``delete``,
                                             ``share`` (liens signés) ; défaut
                                             ``upload`` et ``read``
``ttl``         ``--ttl 15m``                Durée de validité en secondes (défaut 1 h),
                                             au plus ``max_token_seconds`` (7 jours)
``names``       ``--name 'user-42-*'``       Noms de fichiers permis (jokers ``*`` et ``?``).
                                             Les noms sont plats (sans ``/``) : préfixez
                                             par l'utilisateur
``media``       ``--media 'video/*'``        Types de média permis (déduits du nom)
``max_bytes``   ``--max-size 2G``            Taille d'origine maximale d'un envoi (413)
``processing``  ``--processing``             Traitement imposé : ``inline``,
                                             ``background`` ou ``client`` (voir plus bas)
``mode``        ``-m/--mode``                Mode de compression imposé
``codec``       ``--codec``                  Codec des blocs imposé
``origins``     ``--origin``                 Pages web autorisées (``https://app.example.com``),
                                             comparées à l'en-tête ``Origin``
``webhook``     ``--webhook``                URL prévenue des envois de ce jeton
                                             (administrateurs seulement)
``label``       ``--label``                  Texte libre affiché dans la liste
``account``     ``--account``                Administrateurs : jeton pour un autre compte
=============== ============================ ===================================================

La réponse (201) contient le jeton et sa description :
``{"token": "atk_…", "id": "tok_…", "account", "scopes", "issued",
"expires", "names", "media", "max_bytes", "processing", "mode", "codec",
"origins", "webhook", "label", "issuer"}``.

Règles :

* Le jeton s'envoie comme une clé d'API (``Authorization: Bearer atk_…`` ou
  ``X-API-Key``). Pour les lectures seulement (``GET``/``HEAD``), il peut aussi
  passer en paramètre ``?token=`` : c'est ce qu'il faut à ``<video src>`` et
  aux lecteurs natifs (AVPlayer, ExoPlayer, ``video_player``) qui ne savent
  pas ajouter d'en-tête. Gardez ces jetons courts : une URL peut apparaître
  dans les journaux d'un proxy.
* Un jeton ne crée pas d'autre jeton et n'ouvre ni la console ni
  l'administration. Un lien signé qu'il crée (``share``) expire au plus tard
  avec lui.
* ``origins`` protège contre l'usage du jeton par une autre page web. Les
  applications natives n'envoient pas d'en-tête ``Origin`` : pour elles, ce
  sont la durée, les noms et les droits qui limitent le jeton.
* ``GET /v1/account`` avec un jeton décrit ce jeton (champ ``token``).
* Format : ``atk_`` + JSON encodé en base64url + ``.`` + HMAC-SHA256 par le
  secret du service. Aucune base n'est nécessaire : tous les processus qui
  partagent le secret acceptent le jeton.
* Révocation : ``DELETE /v1/tokens/{id}`` (``archon token revoke tok_…`` ou
  ``atk_…``) ; un jeton peut se révoquer lui-même (``DELETE /v1/tokens/self``,
  ``revokeToken()``). Les identifiants révoqués sont gardés dans
  ``STATE/.archon-revoked-tokens.json`` jusqu'à leur expiration ; une requête
  avec un jeton révoqué ou expiré reçoit 401 (``WWW-Authenticate: Bearer
  error="invalid_token"``).
* ``GET /v1/tokens`` (``archon token list``) liste les jetons émis pour le
  compte, d'après le journal d'audit (``?all=1`` : tous les comptes, pour les
  administrateurs) avec leur état : ``active``, ``expired``, ``revoked``.

Envoi et compression
--------------------

``PUT /v1/files/{nom}`` accepte trois traitements :

================== ================================================ ===========================
Traitement         Demande du client                                Réponse
================== ================================================ ===========================
pendant l'envoi    corps brut (par défaut)                          201/200 : le fichier stocké
arrière-plan       ``?background=1`` ou ``Prefer: respond-async``   202 dès la réception,
                                                                    ``Location: /v1/jobs/{id}``
                                                                    et ``Preference-Applied``
par le client      ``Content-Type: application/vnd.archon`` (une    201/200 après vérification
                   archive déjà compressée par le client)           de chaque bloc
================== ================================================ ===========================

Le ``processing`` d'un jeton l'emporte sur la demande du client : ``inline``
ignore ``?background=1``, ``background`` répond toujours 202, ``client``
refuse les corps bruts (415). Le ``mode`` et le ``codec`` d'un jeton
remplacent ceux de la requête.

En ligne de commande : ``archon store film.mkv --background`` puis
``archon jobs``. En Python : ``client.upload(chemin, nom, background=True,
local=False)``. En JavaScript : ``archon.upload(fichier, {compression:
"background" | "server" | "client" | "auto"})``.

Tâches en arrière-plan
----------------------

Le corps est écrit dans ``jobs_dir`` (défaut ``STATE/.archon-jobs``) puis
compressé par ``job_workers`` fils (défaut 2). États : ``queued``,
``running``, ``done``, ``failed``, ``cancelled``.

``GET /v1/jobs?status=&limit=&all=1``
    Les tâches du compte, les plus récentes d'abord (``all=1`` : tous les
    comptes, pour les administrateurs). Un jeton ne voit que les siennes.

``GET /v1/jobs/{id}``
    Notamment ``{"id", "status", "account", "name", "mode", "codec",
    "created", "started", "finished", "received_bytes", "processed",
    "progress", "result", "error", "url", "file_url"}`` ; ``progress`` va de
    0 à 1 et ``result`` décrit le fichier stocké.

``DELETE /v1/jobs/{id}``
    Annule une tâche en attente ou en cours (409 si un autre processus la
    traite) ; une tâche terminée est oubliée.

Les tâches survivent à un redémarrage : celles qui attendaient, ou qu'un
processus arrêté traitait, reprennent (3 tentatives au plus). Les tâches
terminées sont gardées 7 jours (1000 au plus). Un ``jobs_dir`` appartient à
une machine : les processus d'un même hôte le partagent.

Ligne de commande : ``archon jobs`` (``list``, ``show``, ``wait``,
``cancel``) ; Python : ``jobs()``, ``job()``, ``wait_job()``,
``cancel_job()`` ; JavaScript : ``jobs()``, ``job()``, ``waitJob()``,
``cancelJob()``.

Webhooks
--------

Avec ``webhook_url`` (``--webhook-url``), le service envoie un ``POST`` JSON
pour chaque événement : ``file.stored`` (tout envoi), ``file.deleted``,
``job.completed``, ``job.failed`` ::

   {"id": "evt_…", "type": "file.stored", "created": 1767225600,
    "data": {"account": "mon-app", "name": "user-42-clip.mp4", "size": …, "stored_size": …,
             "job": "job_…", "token": "tok_…"}}

En-têtes : ``X-Archon-Event``, ``X-Archon-Delivery`` et ::

   X-Archon-Signature: t=<heure unix>,v1=<hex HMAC-SHA256(secret, "<t>." + corps)>

Le secret est ``webhook_secret`` (``ARCHON_WEBHOOK_SECRET``), sinon une
valeur dérivée du secret du service, visible par les administrateurs
(``GET /v1/admin/integration``, console). Le destinataire vérifie la
signature sur le corps brut et refuse un horodatage de plus de 5 minutes :

.. code-block:: python

   from archon.web.webhooks import verify_signature

   if not verify_signature(secret, request.get_data(), request.headers["X-Archon-Signature"]):
       abort(401)

Les exemples de ``exemples/integration/`` vérifient la signature en Node.js,
Java, Go, PHP, Ruby, Rust et C#. Les livraisons partent d'un fil séparé ; les
erreurs réseau, 408, 429 et 5xx sont retentées après 2, 10 et 30 secondes. Un
jeton peut avoir son propre ``webhook`` (en plus de celui du service).

SDK web
-------

Le service sert le SDK à toute page web, même sans console (``ui = false``),
avec ``Access-Control-Allow-Origin: *`` et un ``ETag`` :

* ``/sdk/archon-client.js`` : ``ArchonClient`` (jetons renouvelés par
  ``getToken``, envoi avec progression et les trois traitements, suivi des
  tâches, liste, téléchargement vérifié, URL de lecture, création de jetons
  côté serveur) ;
* ``/sdk/archon-elements.js`` : les composants ``<archon-uploader>``,
  ``<archon-files>``, ``<archon-player>`` ;
* ``/sdk/archon.js``, ``zstd.js``, ``lzma.js`` : le codec ARCHON en JavaScript
  (compression dans le navigateur, vérification des blocs) ;
* ``/sdk/`` : la liste des fichiers et la version.

Les mêmes fichiers forment le paquet npm ``@archon/sdk``
(``archon-sdk-VERSION.tgz`` joint à chaque version publiée, avec les types
TypeScript) ; ``packaging/sdk/README.md`` en donne le détail.

.. code-block:: html

   <script type="module" src="https://archon.example.com/sdk/archon-elements.js"></script>

   <archon-uploader server="https://archon.example.com" token-url="/api/archon-token"
                    compression="background" prefix="user-42-" accept="video/*" multiple wait></archon-uploader>
   <archon-files server="https://archon.example.com" token-url="/api/archon-token"
                 pattern="user-42-*" player="lecteur"></archon-files>
   <archon-player id="lecteur" server="https://archon.example.com" token-url="/api/archon-token"
                  controls download></archon-player>

L'application garde la main sur l'affichage :

* **style** : variables CSS (``--archon-accent``, ``--archon-radius``,
  ``--archon-font``…), ``::part()`` (``dropzone``, ``media``, ``row``…),
  slots (``icon``, ``placeholder``, ``toolbar``, ``empty``), ``theme`` et
  ``unstyled`` pour repartir de zéro ;
* **fonctions** : ``compression``, ``mode``, ``codec``, ``accept``,
  ``max-size``, ``multiple``, ``manual`` (envoi déclenché par
  l'application), ``.rename``, ``columns`` de la liste, ``controls="none"``
  pour des contrôles maison sur ``player.media`` ;
* **événements** : ``archon-upload-start`` (annulable), ``archon-progress``,
  ``archon-job``, ``archon-uploaded``, ``archon-error``, ``archon-select``,
  ``archon-ready``.

Les composants fonctionnent avec React 19, Vue, Angular, Svelte et se
chargent sans erreur en rendu serveur (Next.js, Nuxt, SvelteKit). La phase
``upload`` de la progression n'existe que dans les navigateurs
(XMLHttpRequest) ; sous Node.js, ``fetch`` ne la mesure pas.

Mobile et autres langages
-------------------------

Les applications natives envoient avec ``Authorization: Bearer atk_…``
(``PUT /v1/files/{nom}?background=1``) et lisent avec l'URL ``?token=`` :

============================ =================================================
Plateforme                   Exemple (``exemples/integration/``)
============================ =================================================
Flutter / Dart               ``flutter/archon.dart`` (``package:http``, ``video_player``)
React Native / Expo          ``react-native/ArchonUpload.tsx`` (``@archon/sdk``, ``expo-video``)
Swift (iOS, macOS)           ``swift/ArchonUpload.swift`` (``URLSession``, ``AVPlayer``)
Kotlin (Android)             ``kotlin/ArchonUpload.kt`` (OkHttp, Media3 ExoPlayer)
Serveurs et scripts          ``java/``, ``go/``, ``rust/``, ``csharp/``, ``php/``,
                             ``ruby/``, ``cpp/``, ``python/``, ``node/``
Tout autre langage           ``GET /v1/openapi.json`` (OpenAPI 3.1, générateurs de clients)
============================ =================================================

``exemples/integration/README.md`` indique ce qui a été vérifié pour chacun.

Console web
-----------

L'onglet **Applications et SDK** de la console permet aux utilisateurs de
créer, lister et révoquer leurs jetons, de suivre leurs tâches, et donne le
code des composants à copier ; les administrateurs y voient en plus l'URL et
le secret des webhooks, les dernières livraisons et la file des tâches
(``docs/interface-web.rst``).

Configuration
-------------

===================== ========================= ===========================================
Champ                 Option                    Rôle
===================== ========================= ===========================================
``max_token_seconds`` ``--max-token-seconds``   Durée maximale d'un jeton (60 s à 1 an,
                                                défaut 7 jours)
``jobs_dir``          ``--jobs-dir``            Dossier des envois en arrière-plan
``job_workers``       ``--job-workers``         Fils de compression (1 à 32, défaut 2)
``webhook_url``       ``--webhook-url``         Destinataire des événements
``webhook_secret``    ``ARCHON_WEBHOOK_SECRET`` Secret de signature
``cors_origins``      ``--cors``                Pages web autorisées à appeler l'API
===================== ========================= ===========================================

Sécurité
--------

* Ne mettez jamais de clé d'API dans une page web ou une application mobile :
  seulement des jetons courts, limités aux noms de l'utilisateur.
* Créez le jeton seulement pour un utilisateur connecté à votre application,
  avec ``names`` à son préfixe, ``media`` et ``max_bytes`` adaptés.
* Vérifiez la signature des webhooks sur le corps brut, en temps constant.
* Seuls l'audio, la vidéo, les images matricielles, le texte et le PDF
  s'affichent dans le navigateur, avec ``Content-Security-Policy: sandbox``
  et ``nosniff`` ; les autres types sont téléchargés : un fichier HTML ou SVG
  envoyé ne s'exécute pas dans l'origine du service.
