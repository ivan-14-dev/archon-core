ARCHON HTTP API v1
==================

The ARCHON service exposes the ARCHON v2 format (``docs/format-v2.rst``,
media type ``application/vnd.archon``) over HTTP. The same application can be
run in several ways, chosen by whoever deploys it:

* ``archon service run`` — built-in multithreaded HTTP/1.1 server, with
  optional built-in HTTPS;
* the Docker image (``Dockerfile``, one target per edition: ``core``,
  ``transfer``, ``live``, ``full``; ``compose.yaml``, ``deploy/caddy/``);
* any WSGI host: ``gunicorn 'archon.web:create_app()'``, uWSGI, mod_wsgi, or
  mounted under a prefix inside Flask, Django, FastAPI/Starlette (through
  ``a2wsgi``) and others;
* in-process: ``archon.web.create_app(...)`` returns a plain WSGI callable.

The machine-readable description is served at ``/v1/openapi.json``
(OpenAPI 3.1). Every path below is relative to the mount point
(``SCRIPT_NAME``).

Configuration
-------------

Values come from, in increasing priority: a TOML or JSON file (``--config``
or ``ARCHON_CONFIG``; keys may sit in an ``[archon]`` table, ``-`` and ``_``
are equivalent), ``ARCHON_<FIELD>`` environment variables, then command-line
options or keyword arguments of ``create_app``. ``none``, ``unlimited`` or an
empty value disables an optional limit.

========================== ============= ================================================
Field / variable           Default       Meaning
========================== ============= ================================================
``host``                   ``127.0.0.1`` Bind address (``0.0.0.0`` in the image)
``port``                   ``8080``      TCP port
``ui``                     ``true``      Serve the web interface at ``/``
``storage_dir``            none          Enables ``/v1/files``; ``/data`` in the image
``store_url``              none          Default store ``main``: ``s3://bucket/prefix?endpoint=…``
                                         or a folder (``docs/stockage.rst``)
``files_dir``              see meaning   Folder of the store ``local``; default
                                         ``STORAGE/files``
``state_dir``              see meaning   Folder of the keys, secret, audit journal and
                                         identities; default ``STORAGE``
``audit_file``             see meaning   Default ``STATE/.archon-audit.jsonl``
``identities_file``        see meaning   Default ``STATE/.archon-identities.json``
``auth``                   ``none``      ``none``, ``api-keys`` or ``oidc``
``keys_file``              see meaning   API key hashes; default ``STATE/.archon-keys``
``secret``                 generated     HMAC secret for signed links; default
                                         ``STATE/.archon-secret`` (0600), or a random
                                         per-process value without storage
``max_upload_bytes``       1 GiB         Request body limit (413)
``max_output_bytes``       4 GiB         Decompressed output limit (413)
``max_account_bytes``      none          Stored bytes per account (413)
``max_processing_seconds`` none          Time limit per request
``cors_origins``           empty         Allowed browser origins, comma separated;
                                         ``*`` allows any origin
``default_mode``           ``balanced``  ``fast``, ``balanced``, ``ultra``, ``boost``, ``streaming``
``block_size``             1 MiB         Default block size (4 KiB to 8 MiB; unset: 8 MiB in boost mode)
``temp_dir``               system        Spool directory for large responses
``quiet``                  ``false``     Disable the access log (built-in server)
``live``                   ``true``      Enable ``/v1/live`` (live streaming)
``max_live_channels``      16            Live channels published at once per account
``max_live_subscribers``   100           Viewers per live channel (429 beyond)
``live_backlog_bytes``     64 MiB        Compressed backlog kept per channel for late
                                         or slow viewers (at least 1 MiB)
``tls_cert``               none          PEM certificate chain: serve HTTPS (built-in
                                         server), reloaded when the file changes
``tls_key``                none          PEM private key, if not inside ``tls_cert``
``tls_auto``               ``false``     HTTPS with an automatic local certificate
                                         authority (``true`` in the full image)
``tls_dir``                see meaning   Files of ``tls_auto``; default
                                         ``STORAGE/.archon-tls``, or a new temporary
                                         directory (new authority) without storage
``tls_hostnames``          empty         Extra names/IPs for the automatic certificate,
                                         comma separated
``hsts_seconds``           ``0``         ``Strict-Transport-Security`` max-age over
                                         HTTPS (0: not sent)
``proxy_headers``          ``false``     Trust ``X-Forwarded-Proto`` from a reverse
                                         proxy for the URLs the API returns
``admin_accounts``         empty         Administrator accounts, comma separated
``max_token_seconds``      7 days        Longest lifetime of an integration token
                                         (60 s to 1 year)
``jobs_dir``               see meaning   Background uploads; default
                                         ``STATE/.archon-jobs``
``job_workers``            2             Threads compressing background uploads (1-32)
``webhook_url``            none          Receives signed events (``docs/integrations.rst``)
``webhook_secret``         derived       Signing secret of the webhooks; default derived
                                         from the service secret
``console_access``         ``users``     ``users`` or ``admins``: who may open the console
``session_seconds``        28800         Console session lifetime (60 s to 30 days)
``oidc_issuer``            none          OpenID provider (``auth = oidc``)
``oidc_client_id``         none          Client registered with the provider
``oidc_client_secret``     none          Secret of a confidential client
``oidc_redirect_uri``      see meaning   Default ``<service URL>/auth/callback``
``oidc_admin_roles``,      empty         Roles, groups, verified e-mails that make
``oidc_admin_groups``,                   administrators
``oidc_admin_emails``
``oidc_user_roles``,       empty         When set, only these roles/groups (and
``oidc_user_groups``                     administrators) may use the service
``oidc_*`` (others)        see meaning   Scopes, claims, audience, CA file, provider
                                         name: ``docs/authentification.rst``
========================== ============= ================================================

Editions and HTTPS
------------------

ARCHON ships as nested editions (``archon/editions.py``; build them with
``tools/editions.py``): ``core`` (codec and CLI, no service), ``transfer``
(this API, client, interface, in-browser player), ``live`` (adds
``/v1/live``) and ``full`` (adds benchmark tools; the default Docker image).
``GET /v1/info`` reports ``"edition"`` and ``"features"``. Without the live
feature, ``/v1/live*`` answers 404, its paths are absent from
``/v1/openapi.json`` and ``"live"`` in ``/v1/info`` is ``{"enabled": false,
"available": false}``.

With ``tls_cert`` or ``tls_auto`` the built-in server speaks HTTPS only
(TLS 1.2 or later, ALPN ``http/1.1``) and ``wsgi.url_scheme`` is ``https``.
A plain HTTP request on the same port gets ``307`` to the same path on
``https://`` (``400`` without a valid ``Host``). ``tls_auto`` keeps, in
``tls_dir``:

* ``ca.pem`` / ``ca-key.pem`` — a private EC P-256 authority valid ten years,
  kept across renewals: give ``ca.pem`` to clients (``curl --cacert``,
  ``ArchonClient(ca_file=...)``, ``archon login --ca-file``, ``--ca-file``,
  ``ARCHON_CA_FILE``, or the system/browser trust store);
* ``cert.pem`` / ``key.pem`` — the server certificate (397 days) for
  ``localhost``, ``127.0.0.1``, ``::1``, the machine name, the bind address
  (unless it is a wildcard) and ``tls_hostnames``; it is reissued when it expires within 30 days or a
  requested name is missing. Private keys are created with mode 0600.

The certificate files are reloaded within seconds after they change, so a
renewal (Let's Encrypt, ``archon service tls``) needs no restart.
``archon service tls`` creates or renews the automatic certificate and prints
its paths, SHA-256 fingerprint and expiry; ``archon service health`` probes
the local service over HTTP or HTTPS and is the image's health check.

Accounts
--------

The deployer chooses one of three models:

``auth = none``
    No accounts. Every request uses the shared ``public`` storage space. Meant
    for local use, private networks, or behind a proxy that controls access.
    ``archon service run`` warns when it listens on a non-loopback address in
    this mode.

``auth = api-keys``
    Each request must carry ``Authorization: Bearer <key>`` or
    ``X-API-Key: <key>``; otherwise 401 with ``WWW-Authenticate``. Keys look
    like ``ark_...``; only their SHA-256 is stored (``keys_file``, one
    ``account:hash`` line per key, reloaded when it changes). Manage them with
    ``archon service add-key ACCOUNT`` (prints the key once),
    ``list-keys`` and ``revoke-key``, or with ``archon.web.ApiKeyStore``.
    ``/v1/health``, ``/v1/info``, ``/v1/openapi.json`` and the interface stay
    public.

``auth = oidc``
    OpenID Connect. The console signs in through the provider
    (``/auth/login``, Authorization Code with PKCE) and keeps a signed
    ``archon_session`` cookie; state-changing requests made with that cookie
    need the ``X-Archon-CSRF`` header from ``/v1/session``. Applications send
    a provider access token (JWT, verified against the provider's JWKS) or an
    ``ark_`` API key in ``Authorization: Bearer``. Administrators are chosen
    by account, role, group or verified e-mail. Details, provider recipes
    (Keycloak, Authentik, Entra ID, Google, Auth0) and security notes:
    ``docs/authentification.rst``.

Custom authenticator (embedding)
    ``create_app(authenticate=function)``: ``function(environ)`` returns the
    account name of the current request (from the host application's
    session, a JWT, a header set by an authenticating proxy...), a dict
    ``{"account", "admin", "name", "email", "roles", "groups"}``, an
    ``archon.web.Identity``, or ``None`` for 401. ARCHON then keeps no user
    database. Integers are accepted; names are lowercased and must match
    ``[A-Za-z0-9_@+-][A-Za-z0-9._@+-]{0,127}``, otherwise the request gets 403.

Integration tokens
    Short-lived, scoped credentials (``atk_...``) that an application backend
    creates (``POST /v1/tokens``) for a browser, a mobile app or a partner.
    They work in every authentication model, like an API key of their
    account, but only for their scopes, file name and media type patterns,
    size limit and origins, until they expire; for reads they may also be
    passed as ``?token=`` (``<video src>``, native players). A token never
    reaches the console or ``/v1/admin/*``. Details:
    ``docs/integrations.rst``.

Administrators (``admin`` in ``/v1/account``) may use ``/v1/admin/*``. With
``auth = none`` they are the requests from the machine itself (loopback, not
relayed by a proxy); with API keys, the accounts in ``admin_accounts``.

Account names are case-insensitive. Each account has its own directory
``STORAGE/files/<account>/``; files of other accounts are invisible (404).

Stateless protocol endpoints
----------------------------

Nothing is stored. Bodies use ``Content-Length`` or chunked transfer coding.

``POST /v1/compress?mode=&block_size=&codec=&filename=&stream=``
    Body: raw bytes. Response: an ARCHON archive (``application/vnd.archon``)
    with ``X-Archon-Original-Size``, ``X-Archon-Compressed-Size`` and
    ``X-Archon-Blocks``. ``filename`` adds ``Content-Disposition`` with
    ``<filename>.archon``. ``codec`` is ``auto`` (default: ``lzma`` in
    ``boost`` mode, else ``zstd`` when the server has it, else ``zlib``),
    ``zstd``, ``zlib`` or ``lzma``; ``/v1/info`` lists ``codecs`` and
    ``default_codec``. An unavailable or unknown codec is a 400. ``mode=boost``
    gives the smallest archives (8 MiB blocks by default) but compresses
    about 10 to 50 times slower than ``balanced``.

``POST /v1/decompress?filename=&stream=``
    Body: an archive. Response: the original bytes, sent only after the whole
    archive (every block and the footer SHA-256) has been verified. A
    malformed or corrupted archive gets 422.

``POST /v1/inspect``
    Body: an archive. Response: ``{"valid", "size", "stored_size", "blocks",
    "ratio", "metadata", "checksum"}`` after full verification, or 422.

Spooled (default) and streamed responses
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

By default the service reads the whole request, writes the result to a
spooled temporary file (memory up to 8 MiB, then ``temp_dir``) and answers
with a ``Content-Length``. This works with every HTTP client, including
browsers and ``http.client``, and a decompression error is always reported
as a clean 422 before any data is sent.

``stream=1`` answers with chunked transfer coding *while* the request body
is still arriving, so memory and disk stay bounded by one block whatever the
size. It needs a full-duplex client that reads the response while it is
still uploading (``curl``, Go ``net/http``, ``aiohttp``...). For
``/v1/decompress?stream=1`` the header and the first block are verified
before the 200 status is committed; corruption found later aborts the
response without the final chunk, so the client sees a truncated transfer
and must discard the output (same contract as ``archon decompress -o -``).

Storage endpoints
-----------------

Available when ``storage_dir`` is set (otherwise 404). ``{name}`` is the
original file name, percent-encoded: 1 to 200 characters (240 UTF-8 bytes),
no ``/ \ < > : " | ? *`` or control characters, no leading dot, no trailing
dot or space, and no Windows reserved name (``CON``, ``NUL``, ``COM1``...).
Invalid names get 400. Files are stored as ARCHON archives
(``{name}.archon``) and replaced atomically.

``GET /v1/account``
    ``{"account", "auth", "method", "admin", "name", "email", "storage",
    "quota_bytes", "used_bytes"}``.

``GET /v1/files``
    ``{"account", "files": [{"name", "media_type", "size", "stored_size",
    "blocks", "etag", "modified", "store"}], "used_bytes", "quota_bytes"}``.
    ``store`` names the storage space holding the archive
    (``docs/stockage.rst``); a store that cannot be reached makes this
    endpoint answer 502 rather than hide files.

``PUT /v1/files/{name}?mode=&block_size=&codec=``
    Raw body: compressed by the server. Body with
    ``Content-Type: application/vnd.archon``: an archive compressed by the
    client, verified completely and stored as is (end-to-end compression,
    the server never sees more than the archive). Responds 201 (created) or
    200 (replaced) with ``ETag``, ``Location`` and the file description.
    ``If-None-Match: *`` refuses to overwrite and ``If-Match: <etag>``
    requires the current version (412 otherwise; checked again just before
    the atomic replacement). A corrupt archive gets 422, an exceeded quota
    413; nothing is stored in either case, nor when the upload is cut.
    Blocks must be at least 4 KiB (``block_size`` below that is a 400; an
    uploaded archive with more than one block per 4 KiB of content is a
    422), which keeps stored overhead and index memory proportional to size.
    With ``?background=1`` or ``Prefer: respond-async`` the body is spooled
    and the answer is 202 at once, with ``Location: /v1/jobs/{id}``,
    ``Preference-Applied: respond-async`` and the job (see *Integration
    endpoints*). An integration token may impose the processing (``inline``,
    ``background``, or ``client``: raw bodies get 415), the mode and the codec.

``GET|HEAD /v1/files/{name}``
    The decompressed content, served from the archive block by block:
    single ``Range`` (206 with ``Content-Range``, 416 when unsatisfiable),
    strong ``ETag``, ``If-None-Match`` (304), ``If-Range``, ``If-Match``.
    Audio, video, raster images, plain text and PDF are served ``inline``
    (with a sandboxing ``Content-Security-Policy`` and ``nosniff``), so a
    ``<video src>`` can seek anywhere; other types, and ``?download=1``, are
    attachments. The first read builds an in-memory block index by verifying
    the whole archive; afterwards each response verifies the blocks it sends.

``GET|HEAD /v1/files/{name}/archive``
    The stored archive itself, with ``Range`` support, for clients that verify
    and decompress locally (``ArchonClient.download``). With ``?redirect=1``
    and an S3 store that allows it (``redirect=true``), the answer is a 307 to
    a presigned URL of the object valid 5 minutes, so the bytes come straight
    from the object store; clients that do not ask get the archive as before.

``GET /v1/files/{name}/info?verify=1``
    Size, stored size, blocks, mode, media type, ETag; ``verify=1`` checks the
    full archive and adds ``"verified": true`` (422 if it is corrupt).

``GET /v1/files/{name}/index``
    The block map of the stored archive, for clients that fetch archive ranges
    and decode them themselves (the web player's Service Worker): ``{"name",
    "media_type", "etag", "archive_etag", "original_size", "archive_size",
    "header_size", "fields", "blocks"}`` where each block is
    ``[original_offset, frame_offset, frame_size, original_size]``. A frame is
    the 64-byte block header, its metadata and its payload
    (``docs/format-v2.rst``), so ``Range: bytes=frame_offset-...`` on
    ``/archive`` returns whole, independently verifiable blocks. Sends
    ``ETag``; ``If-None-Match`` gives 304. ``archive_etag`` is the ETag of
    ``/archive``, to send as ``If-Match`` so a replaced file is detected (412).

``DELETE /v1/files/{name}``
    204; honours ``If-Match``.

``POST /v1/files/{name}/link?ttl=``
    Creates a signed URL valid ``ttl`` seconds (default 3600, at most 7 days,
    and never beyond the expiry of the integration token that asks):
    ``{"path", "archive_path", "index_path", "player_path", "expires",
    "url"}``. ``GET``/``HEAD`` on the content, archive or index with these
    query parameters need no credentials, which
    is what ``<video>`` elements, download managers and sharing require. The
    signature is an HMAC-SHA256 of the account, name and expiry; a tampered or
    expired link gets 403. Links survive restarts when the secret is
    persistent (``storage_dir`` or ``secret``); set the same ``secret`` on
    every replica.

Live endpoints
--------------

Available unless ``live = false`` (then 404). A live channel is a stream
compressed block by block *while it is produced* and fanned out to any number
of viewers. Each viewer receives an ordinary ARCHON v2 archive whose blocks
arrive as soon as they exist; the footer arrives when the stream ends. Every
v2 decoder (``archon.Decompressor``, ``archon.js``, ``curl | archon
decompress - -o -``) therefore plays it progressively and verifies each block
(SHA-256 and zstd/zlib) before releasing its bytes. The *live profile* of the
format is described in ``docs/format-v2.rst``.

Channels belong to the publisher's account and live in memory: a backlog of
at most ``live_backlog_bytes`` compressed bytes, plus the initialisation
segment of media streams (at most 4 MiB). Nothing is written to disk unless
``record`` is requested.

Publishing
~~~~~~~~~~

``POST|PUT /v1/live/{name}?type=&segment=&mode=&block_size=&latency_ms=&codec=&public=&record=``
    One long request; the channel exists while it lasts and ends with it.
    The body is either raw bytes (``Content-Length`` or chunked; the server
    cuts and compresses them) or, with ``Content-Type:
    application/vnd.archon``, an archive compressed by the publisher, whose
    blocks are verified and relayed without recompression (end-to-end
    compression; what ``ArchonClient.publish`` and ``archon live publish``
    send by default). The response, sent when the stream ends, is the channel
    summary (see ``/info``) plus ``received_bytes``; a malformed stream gets
    422 and a second publisher on the same name 409.

    * ``type``: media type (default from the name), e.g.
      ``video/webm;codecs="vp9,opus"`` (codec lists must be quoted).
    * ``segment``: how key points are found, so that viewers can join at any
      time: ``bytes`` (every block), ``webm`` (everything before the first
      Matroska Cluster is the init segment) or ``mp4`` (fragmented MP4/CMAF:
      ``ftyp``+``moov`` init). With video, a Cluster or fragment is a key
      point only if its first video frame is a keyframe (SimpleBlock flag,
      BlockGroup without ReferenceBlock; ``trun``/``tfhd``/``trex`` sample
      flags), so a late viewer always gets a decodable stream; without video
      each Cluster or fragment is one. Publishers should start Clusters and
      fragments on keyframes (MediaRecorder does; with ``ffmpeg``, MP4
      ``-movflags frag_keyframe+empty_moov``, WebM ``-cluster_time_limit``
      slightly above the keyframe interval in milliseconds). The default follows
      ``type``.
    * ``mode``: compression mode (default ``fast``; ``boost`` is refused
      here, its encoder is too slow for live latency); ``codec`` as for
      ``/v1/compress`` (raw bodies only). ``block_size``: maximum
      block size, 4 KiB to 8 MiB (default 256 KiB). Small and large blocks
      are both valid: blocks are cut at the size limit, at each key point
      and after ``latency_ms``.
    * ``latency_ms``: the longest a received byte waits before being sent in
      a block (default 100, 0 = a block per read, at most 60000).
    * ``public=1``: anyone who knows the account and name may watch.
    * ``record=1`` (or ``record=<file name>``): store the stream as a normal
      file (seekable, playable, downloadable) while it plays. The recording
      reads the channel like a viewer and is recompressed with the service
      block size; quota applies. Live WebM has no duration, so the last block
      timestamp is written into the saved file to make it seekable.

``POST /v1/live/{name}/append?seq=&final=`` (+ the options above on ``seq=0``)
    For clients that cannot stream a request body (browsers over HTTP/1.1):
    successive small requests. ``seq=0`` creates the channel; then
    ``seq=1, 2...`` in order. Repeating an already received ``seq`` is
    harmless (``"duplicate": true``), so a failed request can be retried; a
    ``seq`` in the future gets 409. ``final=1`` ends the stream. The channel
    ends after 60 seconds without appends (``end: "timeout"``). Response:
    ``{"seq", "next", "duplicate", "channel"}``.

``DELETE /v1/live/{name}``
    The owner ends the channel (``end: "stopped"``); 204.

Watching
~~~~~~~~

``GET /v1/live/{name}?from=&raw=&lag=&account=``
    A chunked response that lasts as long as the channel. ``from``:

    * ``live`` (default): the latest key point, i.e. the most recent point a
      decoder can start from; for media streams the init segment is sent
      first, so a viewer joining late starts playing at once;
    * ``start``: the oldest key point still in the backlog;
    * ``now``: the next key point;
    * a block id: resume exactly there after a disconnection (block ids are
      absolute; the init segment is not repeated). If that block has left the
      backlog, the viewer restarts at the latest key point.

    Without ``raw``, the body is an archive (``application/vnd.archon``):
    block ids are the channel sequence numbers, so a gap reveals skipped
    blocks. Its block metadata carries ``time`` (publication time, ms since
    the epoch, for latency measurement), ``key``, ``init``, empty
    ``heartbeat`` blocks every 10 s of silence (the id of a heartbeat is the
    next id to expect) and a last empty block ``{"end": reason}``
    (``complete``, ``stopped``, ``aborted``, ``timeout``, ``error``,
    ``shutdown``) before the footer. ``X-Archon-Live-Start`` gives the first
    block id. ``raw=1`` sends the original bytes instead (for ``<video>``,
    ``ffplay``, ``tail``-like tools), with the channel's media type when it
    is safe to display inline, otherwise as an attachment.

    A viewer too slow for the backlog skips to the latest key point
    (``lag=skip``, the default) or is disconnected (``lag=close``). Viewers
    beyond ``max_live_subscribers`` get 429; an ended channel 404.

    ``account=<owner>`` watches a public channel of another account. Signed
    links (below) need no credentials.

``GET /v1/live``
    The account's channels: ``{"account", "channels": [info...]}``.

``GET /v1/live/{name}/info?account=``
    ``{"account", "name", "media_type", "segment", "mode", "block_size",
    "public", "created", "updated_ms", "closed", "end", "subscribers",
    "total_subscribers", "blocks", "next_id", "first_id", "backlog_blocks",
    "backlog_bytes", "init_bytes", "input_bytes", "output_bytes", "ratio",
    "input_rate", "output_rate", "recording"}`` (rates in bytes per second
    over the last 5 seconds; ``recording`` when ``record`` was used, with
    ``status`` ``recording``/``saved``/``failed`` and, for WebM,
    ``duration_ms``).

``POST /v1/live/{name}/link?ttl=``
    A signed link to watch the channel without credentials: ``{"path",
    "info_path", "player_path", "expires", "url", "player_url"}``.
    ``player_path`` opens the web interface's live player on the channel.

Examples::

    # Publish a webcam (any ffmpeg input) and watch it in a browser or a player
    ffmpeg -f v4l2 -i /dev/video0 -c:v libvpx -deadline realtime -f webm - |
        curl -T - -H 'Content-Type: video/webm' "$URL/v1/live/cam.webm?record=1"
    curl -N "$URL/v1/live/cam.webm?raw=1" | ffplay -

    # Follow a log with verification, resuming after cuts
    tail -f app.log | archon live publish app.log
    archon live watch app.log --from start

Integration endpoints
---------------------

``POST /v1/tokens``
    ``{"scopes", "ttl", "names", "media", "max_bytes", "processing", "mode",
    "codec", "origins", "webhook", "label", "account"}`` (all optional;
    ``webhook`` and another ``account``: administrators) → 201 ``{"token":
    "atk_...", "id": "tok_...", "account", "scopes", "issued", "expires",
    ...}``. 403 with an integration token, 400 for invalid options.

``GET /v1/tokens?all=&limit=``
    Tokens issued for the account (from the audit journal, newest first) with
    ``state`` ``active``, ``expired`` or ``revoked``; ``all=1``: every account
    (administrators). With an integration token: that token only.

``DELETE /v1/tokens/{id}``
    204. ``self`` revokes the calling integration token; a token cannot revoke
    another one. Revoked tokens get 401 ``WWW-Authenticate: Bearer
    error="invalid_token"``.

``GET /v1/jobs?status=&limit=&all=``, ``GET|DELETE /v1/jobs/{id}``
    Background uploads (``queued``, ``running``, ``done``, ``failed``,
    ``cancelled``): ``{"id", "status", "account", "name", "progress",
    "received_bytes", "processed", "result", "error", "url", "file_url",
    ...}``. Integration tokens need ``upload`` and see only their own jobs.
    ``DELETE`` cancels a queued or running job (409 when another process
    runs it) and forgets a finished one. Jobs resume after a restart; finished
    ones are kept 7 days (at most 1000).

``GET /sdk/``, ``GET /sdk/{file}``
    The browser SDK, served to any page (``Access-Control-Allow-Origin: *``,
    ``ETag``, 5 minutes of cache) even with ``ui = false``:
    ``archon-client.js``, ``archon-elements.js``, ``archon.js``, ``zstd.js``,
    ``lzma.js``; ``/sdk/`` lists them with the version.

Webhooks
    With ``webhook_url``, every ``file.stored``, ``file.deleted``,
    ``job.completed`` and ``job.failed`` is POSTed as JSON ``{"id", "type",
    "created", "data"}`` with ``X-Archon-Signature: t=<unix
    time>,v1=<hex HMAC-SHA256(secret, "<t>." + body)>``; retried after 2, 10
    and 30 s on network errors, 408, 429 and 5xx.

Service endpoints
-----------------

``GET /v1/health`` returns ``{"status": "ok", "version"}``. ``GET /v1/info``
returns the protocol, the edition and its features, modes, limits,
authentication model, whether storage and the interface are enabled, and the
live settings (``"live": {"enabled", "available",
"segments", "starts", "max_channels", "max_subscribers", "backlog_bytes",
"block_size", "latency_ms", "max_latency_ms", "heartbeat_ms",
"append_idle_seconds"}``). ``GET /v1/openapi.json`` is the OpenAPI document.
``/`` serves the web interface (``ui = true``) or a small JSON index.

Integrated player. The interface (``/ui/``) plays stored files and live
channels while they are decompressed in the browser:

* live channels are fetched as archives, verified block by block with
  ``archon.js`` and appended to a ``<video>``/``<audio>`` through Media
  Source Extensions (WebM, fragmented MP4), shown as text, or kept for
  download; the player follows the live edge, shows the latency and skipped
  blocks, and reconnects at the next block id after a cut;
* stored files are played through a Service Worker (``/ui/sw.js``, served
  with ``Service-Worker-Allowed``): ``/ui/play/{name}?<signed link>`` is
  answered in the browser by fetching only the archive frames covering each
  requested ``Range`` (from ``/index``) and decompressing them locally, so
  only compressed bytes cross the network and seeking stays instant. Without
  a Service Worker (no secure context, old browser), ``/ui/play/...``
  redirects (307) to the server-decompressed content.

Sessions and administration
---------------------------

``GET /v1/session``
    Always 200: ``{"authenticated", "auth", "login"}`` plus, when signed in,
    the identity (``account``, ``method``, ``admin``, ``name``, ``email``,
    ``roles``, ``groups``), ``console_allowed`` and, for a console session,
    ``csrf`` and ``expires``.

``GET /auth/login?next=#/page&prompt=``, ``GET /auth/callback``, ``POST /auth/logout``
    OpenID Connect sign-in, provider redirect and sign-out (``auth = oidc``;
    404 otherwise). ``logout`` answers ``{"logged_out", "logout_url"}``, the
    provider's end-session URL.

``GET /v1/admin/identities``, ``GET|POST /v1/admin/keys``, ``DELETE /v1/admin/keys/{account}``, ``GET /v1/admin/audit?limit=&event=&account=``
    Administrators only (403 otherwise): access rules and known identities,
    API keys (``POST {"account"}`` → 201 ``{"account", "key"}``; 409 when API
    keys are not enabled), security journal (newest first).

``GET|PUT /v1/admin/storage``
    Administrators only. ``GET`` returns ``{"enabled", "default",
    "default_locked", "stores": [{"name", "source", "editable", "default",
    "description", "definition", "error"}], "routes": [{"store", "account",
    "name", "media", "source", "editable"}], "paths": [{"name", "value",
    "saved", "locked"}], "restart_required", "settings_file", "editable"}``.
    ``source`` is ``code``, ``config`` or ``console``; only console stores and
    routes are editable. Secret keys are never returned (``"********"``);
    sending the masked value back keeps the saved key. ``PUT {"stores"?:
    {name: {"url", ...options}}, "routes"?: [{"store", "account"?, "name"?,
    "media"?}], "default"?: name|null}`` replaces the given parts (console
    entries only) and answers like ``GET``. Removing a store also removes its
    routes and default; a route with the same three patterns as an earlier
    one is a 400.

``PUT /v1/admin/storage/paths``
    ``{"state_dir"|"files_dir"|"keys_file"|"audit_file"|"identities_file"|"temp_dir"|"jobs_dir":
    path|null}``: saved locations of the service databases (absolute paths,
    400 otherwise), applied at the next start (``restart_required``); a
    location set by configuration stays in force (``locked``).

``POST /v1/admin/storage/test``
    ``{"store": name}`` or ``{"url", ...options}``: writes, reads back by range
    and deletes a test object; ``{"ok": true, "write_ms", "read_ms",
    "total_ms"}`` or ``{"ok": false, "error"}``.

``POST /v1/admin/storage/migrate``
    ``{"account"?, "dry_run": true}`` (dry run by default): moves files to the
    store chosen by the current routes, verifying each copy before deleting
    the source. ``{"dry_run", "moves": [{"account", "name", "from", "to",
    "bytes", "status", "error"?}]}`` with ``status`` ``planned``, ``moved`` or
    ``failed``.

``GET /v1/admin/integration``
    Administrators only: ``{"webhooks": {"url", "secret", "secret_source",
    "events", "deliveries", "signature"}, "jobs": {"directory",
    "persistent", "workers", "counts"}, "tokens": {...}, "sdk": {"base",
    "files", "version"}}``.

Errors
------

Errors are JSON: ``{"error": "<message>", "code": <status>}``. 400 invalid
request or name, 401 missing or invalid key or token, 403 refused account,
administrator required, missing CSRF header, invalid link or cross-site
request, 404 unknown file or path, 405 wrong method, 409 API keys not
enabled (admin) or job run by another process, 411 missing length, 412
failed precondition, 413 limit or quota, 415 raw body refused by a token
that requires client compression, 416 invalid range, 422 invalid or corrupted archive, 500 unexpected
error, 502 storage space unreachable or refusing the request, 503 identity
provider unreachable.

Browsers and CORS
-----------------

The interface uses the same origin and needs no CORS. For another web
application, list its origin in ``cors_origins``: preflight requests are
answered and ``ETag``, ``Content-Range``, ``Content-Disposition``,
``Location`` and the ``X-Archon-*`` headers are exposed. State-changing
requests that browsers label ``Sec-Fetch-Site: cross-site`` are refused with
403 unless their origin is allowed, which protects cookie-based custom
authenticators against cross-site request forgery.

Deployment notes
----------------

* The built-in server speaks HTTP/1.1 (keep-alive, chunked bodies,
  ``Expect: 100-continue`` answered only when the body is actually read, so
  an early 401 or 413 is not preceded by an upload). For public access,
  either enable its HTTPS (``tls_cert``/``tls_key`` or ``tls_auto``, see
  above) or put a reverse proxy (Caddy, nginx, Traefik) in front with
  ``proxy_headers = true``, and raise the proxy's body size limit
  (``client_max_body_size``) and timeouts.
* With mod_wsgi, add ``WSGIPassAuthorization On`` or use ``X-API-Key``.
* The quota is checked before and during an upload, but concurrent uploads to
  one account can exceed it slightly.
* Several workers or replicas can share ``storage_dir``: archives are
  replaced atomically, the keys file is reloaded when it changes and the
  link secret is shared through the storage directory.
* Live streaming keeps long requests open. Behind a reverse proxy, disable
  request and response buffering for ``/v1/live`` (nginx:
  ``proxy_request_buffering off; proxy_buffering off;``, a long
  ``proxy_read_timeout``; ARCHON sends ``X-Accel-Buffering: no``). Channels
  are held in one process: with several workers or replicas, route a
  channel's publisher and viewers to the same instance (or run one live
  instance). The built-in server reads published bodies as they arrive, so
  it gives the lowest latency.
* The service never transcodes: data is restored bit for bit. Fast seeking
  comes from block-level random access and HTTP ranges, not from lossy
  quality levels.
