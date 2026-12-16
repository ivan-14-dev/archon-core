"""ARCHON editions: one protocol, four nested distributions.

========  ===============  =====================================================
Edition   Distribution     Contents
========  ===============  =====================================================
core      archon-core      Compression and decompression only: library, CLI,
                           partial (range) reads. No network code.
transfer  archon-transfer  core + transfer over HTTP/HTTPS: service, client,
                           accounts, signed links, web UI, in-browser player.
live      archon-live      transfer + live streaming (``archon.live``,
                           ``/v1/live``, live player).
full      archon-engine    live + benchmark tools + desktop application;
                           shipped as the container image (HTTPS by default)
                           and as desktop installers (Windows, macOS, Linux).
========  ===============  =====================================================

All editions read and write the same ARCHON v2 archives and speak the same
HTTP API, so they interoperate. ``tools/editions.py`` builds each edition from
the source tree; a built edition records its name in ``archon/_edition.py``
(the source tree itself is the full edition).
"""

from dataclasses import dataclass

# Where the transfer, live and full editions are published (archon-core is open source).
RELEASES_URL = "https://github.com/baysiva/archon-releases/releases"


@dataclass(frozen=True)
class Feature:
    name: str
    description: str
    files: tuple = ()  # Package files only this feature ships (relative to archon/).


@dataclass(frozen=True)
class Edition:
    name: str
    distribution: str
    description: str
    features: tuple


FEATURES = {feature.name: feature for feature in (
    Feature("codec", "Block compression/decompression with integrity checks (library, archive format)"),
    Feature("cli", "Command line: compress, decompress, inspect, partial reads, local media server, "
            "extraction of zip, rar, 7z, tar... archives"),
    Feature("transfer", "HTTP service, Python client, accounts, OpenID Connect sign-in, administrators, "
                        "audit log, quotas, signed links, object storage (S3) and routing rules, web UI, "
                        "integration tokens, background uploads, webhooks, browser SDK",
            ("client.py", "web/__init__.py", "web/_http.py", "web/app.py", "web/auth.py", "web/auth_http.py",
             "web/config.py", "web/identity.py", "web/jwt.py", "web/oidc.py", "web/openapi.py", "web/server.py",
             "web/storage_http.py", "storage/__init__.py", "storage/base.py", "storage/local.py",
             "storage/memory.py", "storage/router.py", "storage/s3.py",
             "web/integration.py", "web/integration_http.py", "web/jobs.py", "web/webhooks.py",
             "web/static/index.html", "web/static/app.js", "web/static/style.css",
             "web/static/archon-client.js", "web/static/archon-elements.js")),
    Feature("https", "Built-in HTTPS: certificates, automatic local certificate authority, HSTS",
            ("web/tls.py",)),
    Feature("player", "In-browser decompression: JavaScript codec, Service Worker media player",
            ("web/static/archon.js", "web/static/zstd.js", "web/static/lzma.js", "web/static/player.js",
             "web/static/sw.js")),
    Feature("live", "Live streaming: publish/watch channels, late join, resume, recording, live player",
            ("live.py", "streaming/webm.py", "web/live_http.py", "web/static/live.js",
             "web/static/webm.js")),
    Feature("tools", "Comparative benchmarks and research modules",
            ("utils/comparative_benchmark.py", "utils/monitoring.py", "processors/__init__.py",
             "processors/hybrid_modeler.py")),
    Feature("container", "Container image: HTTPS by default, persistent volume, health check"),
    Feature("desktop", "Desktop application: window for Windows, macOS and Linux, installers",
            ("desktop/__init__.py", "desktop/__main__.py", "desktop/app.py", "desktop/jobs.py",
             "desktop/icon.py", "desktop/theme.py")),
)}

EDITIONS = {edition.name: edition for edition in (
    Edition("core", "archon-core", "Compression and decompression only", ("codec", "cli")),
    Edition("transfer", "archon-transfer", "Compressed transfers over HTTP/HTTPS",
            ("codec", "cli", "transfer", "https", "player")),
    Edition("live", "archon-live", "Transfers and live streaming",
            ("codec", "cli", "transfer", "https", "player", "live")),
    Edition("full", "archon-engine", "Everything: container image with HTTPS, desktop application",
            ("codec", "cli", "transfer", "https", "player", "live", "tools", "container", "desktop")),
)}

# CLI commands that need a feature beyond the core edition.
COMMANDS = {"service": "transfer", "remote": "transfer", "live": "live", "compare": "tools",
            "desktop": "desktop", "channels": "live",
            **dict.fromkeys(("login", "logout", "profile", "store", "restore", "list", "delete", "transfer",
                             "link", "usage", "status", "token", "jobs"), "transfer")}


class EditionError(ImportError):
    """The requested feature is not part of the installed edition."""


def current():
    """Name of the installed edition."""
    try:
        from ._edition import EDITION
    except ImportError:
        return "full"
    return EDITION


def edition(name=None):
    return EDITIONS[current() if name is None else name]


def lowest_edition(feature):
    """The smallest edition that includes ``feature``."""
    return next(item for item in EDITIONS.values() if feature in item.features)


def _shipped(feature):
    from importlib import resources

    root = resources.files(__package__)
    return all(root.joinpath(*path.split("/")).is_file() for path in FEATURES[feature].files)


def has(feature):
    """True if the installed edition includes ``feature`` and its files are present."""
    if feature not in FEATURES:
        raise ValueError(f"Unknown feature: {feature}")
    return feature in edition().features and _shipped(feature)


def missing_message(feature, what=None):
    needed = lowest_edition(feature)
    what = what or FEATURES[feature].description.split(":")[0]
    return (f"{what} is not part of the ARCHON {current()} edition; install the {needed.name} edition "
            f"or above (pip install {needed.distribution}; downloads: {RELEASES_URL}).")


def require(feature, what=None):
    """Raise EditionError unless ``feature`` is available."""
    if not has(feature):
        raise EditionError(missing_message(feature, what))


def describe():
    """JSON-ready summary of the installed edition."""
    installed = edition()
    from .core import native

    return {"edition": installed.name, "distribution": installed.distribution,
            "description": installed.description,
            "features": [name for name in FEATURES if has(name)],
            "native": native.describe()}
