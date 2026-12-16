"""Profiles: named connections to ARCHON services.

The configuration file (``$ARCHON_CLIENT_CONFIG``, else ``contexts.json`` in the user
configuration directory) is written atomically with mode 0600::

    {"current": "prod",
     "contexts": {"prod": {"url": "https://archon.example.com", "api_key": "...",
                           "ca_file": "/etc/archon/ca.pem", "description": "..."}}}

Which service a command talks to, from the highest priority:

1. ``--url`` (with ``--api-key``/``--ca-file``, else ``ARCHON_API_KEY``/``ARCHON_CA_FILE``);
2. ``--profile NAME`` (``--context`` in ARCHON 2.4);
3. ``ARCHON_URL`` (same credentials as 1);
4. ``ARCHON_PROFILE`` (``ARCHON_CONTEXT`` in ARCHON 2.4);
5. the current profile (``archon profile use``);
6. the ``default`` profile: http://127.0.0.1:8080 with ``ARCHON_API_KEY``/``ARCHON_CA_FILE``.

The file keeps its 2.4 name and keys (``contexts``). A stored profile carries its own credentials: the ``ARCHON_API_KEY`` meant
for another service is never sent to it; only explicit ``--api-key`` and
``--ca-file`` options override them.
"""

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

DEFAULT_URL = "http://127.0.0.1:8080"
DEFAULT_NAME = "default"
# Two characters at least, so that C:\file on Windows is never read as CONTEXT:NAME.
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{1,62}\Z")
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


def config_path():
    explicit = os.environ.get("ARCHON_CLIENT_CONFIG")
    if explicit:
        return Path(explicit)
    import click

    return Path(click.get_app_dir("archon")) / "contexts.json"


def check_name(name):
    if name == DEFAULT_NAME:
        raise ValueError(f"'{DEFAULT_NAME}' is reserved for ARCHON_URL or {DEFAULT_URL}")
    if not isinstance(name, str) or not _NAME.match(name):
        raise ValueError(f"invalid profile name '{name}': 2 to 63 letters, digits, '.', '_' or '-', "
                         "starting with a letter or digit")
    return name


def normalize_url(url):
    """Return an http(s) URL without trailing slash; a bare host gets https://
    (http:// for this machine), like ``docker login``."""
    url = (url or "").strip()
    if "://" not in url:
        host = urlsplit("//" + url).hostname or ""
        url = ("http://" if host in _LOCAL_HOSTS else "https://") + url
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"invalid service URL '{url}': expected http(s)://host[:port][/path]")
    if parts.query or parts.fragment:
        raise ValueError(f"invalid service URL '{url}': no query or fragment allowed")
    return url.rstrip("/")


def name_for(url):
    """A context name derived from a URL: host, plus -PORT if one is given."""
    parts = urlsplit(url)
    name = parts.hostname or "archon"
    if parts.port is not None:
        name += f"-{parts.port}"
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", name).strip("-._")[:63]
    return name if _NAME.match(name) and name != DEFAULT_NAME else "archon-" + name


def mask(key):
    if not key:
        return None
    return key[:4] + "..." if len(key) > 12 else "***"


class Store:
    """The contexts file; nothing is written until ``save()``."""

    def __init__(self, path=None):
        self.path = Path(path) if path is not None else config_path()
        self.data = self._load()

    def _load(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {"current": None, "contexts": {}}
        except (OSError, ValueError) as error:
            raise ValueError(f"cannot read {self.path}: {error}") from None
        if not isinstance(data, dict) or not isinstance(data.get("contexts", {}), dict):
            raise ValueError(f"{self.path} is not an ARCHON configuration file")
        data.setdefault("contexts", {})
        data.setdefault("current", None)
        return data

    @property
    def contexts(self):
        return self.data["contexts"]

    @property
    def current(self):
        """The current context name, ``default`` when none is selected."""
        name = self.data.get("current")
        return name if name in self.contexts else DEFAULT_NAME

    def __contains__(self, name):
        return name == DEFAULT_NAME or name in self.contexts

    def get(self, name):
        """The stored entry of ``name``; the ``default`` context has none."""
        if name == DEFAULT_NAME:
            return {}
        try:
            return self.contexts[name]
        except KeyError:
            raise ValueError(f"profile '{name}' does not exist (see: archon profile list)") from None

    def find_url(self, url):
        return next((name for name, entry in self.contexts.items() if entry.get("url") == url), None)

    def set(self, name, url, *, api_key=None, ca_file=None, description=None):
        check_name(name)
        entry = {"url": normalize_url(url)}
        if api_key:
            entry["api_key"] = api_key
        if ca_file:
            entry["ca_file"] = os.path.abspath(os.fspath(ca_file))
        if description:
            entry["description"] = description
        self.contexts[name] = entry
        return entry

    def remove(self, name):
        self.get(name)
        if name == DEFAULT_NAME:
            raise ValueError(f"the '{DEFAULT_NAME}' profile cannot be removed")
        del self.contexts[name]
        if self.data.get("current") == name:
            self.data["current"] = None

    def use(self, name):
        self.get(name)
        self.data["current"] = None if name == DEFAULT_NAME else name

    def save(self):
        import tempfile

        directory = self.path.parent
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        # mkstemp creates the file with mode 0600: API keys are never world-readable.
        handle, staging = tempfile.mkstemp(dir=directory, prefix=".config-", suffix=".tmp")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(self.data, stream, indent=2, ensure_ascii=False)
                stream.write("\n")
            os.replace(staging, self.path)
        except BaseException:
            try:
                os.unlink(staging)
            except OSError:
                pass
            raise


@dataclass(frozen=True)
class Endpoint:
    url: str
    api_key: Optional[str]
    ca_file: Optional[str]
    context: Optional[str]  # None when the URL came from --url or ARCHON_URL
    source: str


def resolve(url=None, api_key=None, ca_file=None, context=None, *, environ=None, store=None):
    """The service to use; see the module documentation for the order."""
    env = os.environ if environ is None else environ

    def direct(value, source, name=None):
        return Endpoint(normalize_url(value), api_key or env.get("ARCHON_API_KEY") or None,
                        ca_file or env.get("ARCHON_CA_FILE") or None, name, source)

    def stored(name, source):
        if name == DEFAULT_NAME:
            return direct(env.get("ARCHON_URL") or DEFAULT_URL, source, DEFAULT_NAME)
        entry = (store or Store()).get(name)
        return Endpoint(entry["url"], api_key or entry.get("api_key"), ca_file or entry.get("ca_file"),
                        name, source)

    if url:
        return direct(url, "--url")
    if context:
        return stored(context, "--profile")
    if env.get("ARCHON_URL"):
        return direct(env["ARCHON_URL"], "ARCHON_URL")
    for variable in ("ARCHON_PROFILE", "ARCHON_CONTEXT"):
        if env.get(variable):
            return stored(env[variable], variable)
    store = store or Store()
    return stored(store.current, "current profile" if store.current != DEFAULT_NAME else "default")
