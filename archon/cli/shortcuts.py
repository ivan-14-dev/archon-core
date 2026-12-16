"""Everyday commands to work with ARCHON services.

=======================================  ========================================
Command                                  Purpose
=======================================  ========================================
archon login URL / logout                save a service (profile) and its key
archon profile list|use|add|remove|...   named services: URL, key, CA
archon store FILE [NAME]                 compress here, store on the service
archon restore NAME [-o PATH]            fetch, verify every block, restore
archon list / delete NAME...             stored files
archon transfer SOURCE DESTINATION       machine <-> service, service -> service
archon link NAME --ttl 1d                signed link that needs no credentials
archon token create / jobs               see integration_cli: application tokens,
                                         background uploads
archon usage / status / version          space saved, service, versions
archon channels                          live channels: viewers, rates, ratio
archon verify ARCHIVE|:NAME              full integrity check (exit status)
archon completion bash|zsh|fish          shell completion
=======================================  ========================================

A stored file is written ``:NAME`` (selected service) or ``PROFILE:NAME``.
The names of ARCHON 2.4 (push, pull, ls, rm, cp, share, df, info, ps and
context) still work, hidden, with a deprecation warning (see ``RENAMED``).
"""

# http.client, ssl, socket and tempfile load in the commands using them: they
# would slow down every small 'archon compress' run (test_interfaces).
import copy
import dataclasses
import fnmatch
import json
import os
import re
import sys
import time
from contextlib import contextmanager

import click

from .. import __version__, editions
from . import contexts
from ._common import CODECS, MODES, STDIO, WORKERS_HELP, binary_stdout, progress_enabled, \
    silence_closed_stdout, workers as worker_count
from .progress_display import ProgressDisplay, format_bytes, format_duration

# -- Connection ----------------------------------------------------------------


def complete_contexts(ctx, param, incomplete):
    try:
        names = [contexts.DEFAULT_NAME, *contexts.Store().contexts]
    except ValueError:
        return []
    return [name for name in names if name.startswith(incomplete)]


profile_options = [
    click.option("-p", "--profile", "profile_name", default=None, shell_complete=complete_contexts,
                 help="Service profile for this command (env ARCHON_PROFILE; see 'archon profile list')"),
    # ARCHON 2.4 name, kept for scripts.
    click.option("-c", "--context", "context_name", default=None, hidden=True),
]
PROFILE_PARAMS = ("profile_name", "context_name")


def selected_profile(ctx):
    root = ctx.find_root().params
    return root.get("profile_name") or root.get("context_name")


connection_options = [
    click.option("--url", default=None,
                 help="Service URL; overrides profiles (env ARCHON_URL; default: current profile, "
                      "else http://127.0.0.1:8080)"),
    click.option("--api-key", default=None,
                 help="API key (default: the profile's, or ARCHON_API_KEY with --url/ARCHON_URL)"),
    click.option("--ca-file", type=click.Path(exists=True, dir_okay=False), default=None,
                 help="Also trust this CA (e.g. the service's ca.pem) for https URLs "
                      "(default: the profile's, or ARCHON_CA_FILE)"),
]


def with_options(options):
    def decorate(function):
        for option in reversed(options):
            function = option(function)
        return function
    return decorate


def store():
    try:
        return contexts.Store()
    except ValueError as error:
        raise click.ClickException(str(error)) from error


def endpoint(ctx, url=None, api_key=None, ca_file=None):
    """The service selected by group options, then the global ones, then profiles."""
    root = ctx.find_root().params
    try:
        return contexts.resolve(url or root.get("url"), api_key or root.get("api_key"),
                                ca_file or root.get("ca_file"), selected_profile(ctx))
    except ValueError as error:
        raise click.ClickException(str(error)) from error


class RemoteError(click.ClickException):
    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def _unreachable():
    import http.client
    import socket
    import ssl

    return ConnectionError, TimeoutError, socket.gaierror, ssl.SSLError, http.client.HTTPException


def _call_errors():
    import http.client

    return OSError, ValueError, http.client.HTTPException


class Remote:
    """A client for one endpoint whose failures become short CLI errors."""

    def __init__(self, target, timeout=300):
        if not editions.has("transfer"):
            raise click.ClickException(editions.missing_message("transfer", "Using an ARCHON service"))
        from ..client import ArchonClient

        self.target = target
        try:
            self.client = ArchonClient(target.url, target.api_key, ca_file=target.ca_file, timeout=timeout)
        except (ValueError, OSError) as error:
            raise click.ClickException(f"{target.url}: {error}") from error

    def error(self, error):
        from ..client import ArchonHTTPError

        if isinstance(error, ArchonHTTPError):
            hint = ""
            if error.status == 401:
                hint = f" (log in: archon login {self.target.url})"
            return RemoteError(f"{self.target.url}: {error}{hint}", error.status)
        if isinstance(error, _unreachable()):
            where = f"profile '{self.target.context}'" if self.target.context else self.target.source
            return RemoteError(f"cannot reach {self.target.url} ({where}): {error}. "
                               "Is the service running? See: archon profile list")
        return RemoteError(str(error))

    def __call__(self, method, *args, **kwargs):
        from ..client import ArchonHTTPError

        try:
            return getattr(self.client, method)(*args, **kwargs)
        except (ArchonHTTPError, *_call_errors()) as error:
            raise self.error(error) from error

    def describe(self):
        target = self.target
        return f"{target.url} (profile {target.context})" if target.context else target.url


def remote(ctx):
    return Remote(endpoint(ctx))


def parse_ref(text, known=None):
    """``(profile, name)`` if ``text`` names a stored file, else None.

    ``:NAME`` uses the selected service (profile ``""``); ``PROFILE:NAME``
    needs an existing profile, so ``C:\\path`` and ``./a:b`` stay local.
    """
    if text.startswith(":"):
        return "", text[1:]
    prefix, colon, name = text.partition(":")
    if not colon or not prefix or "/" in prefix or "\\" in prefix:
        return None
    if known is None:
        known = store()
    return (prefix, name) if prefix in known else None


def remote_for(ctx, context_name):
    """The service of a ``:NAME`` (``""``: the selected one) or ``PROFILE:NAME`` reference."""
    if not context_name:
        return remote(ctx)
    try:
        return Remote(contexts.resolve(context=context_name))
    except ValueError as error:
        raise click.ClickException(str(error)) from error


def complete_files(ctx, param, incomplete):
    try:
        listing = Remote(endpoint(ctx), timeout=3).client.files()
    except Exception:
        return []
    return [item["name"] for item in listing.get("files", []) if item["name"].startswith(incomplete)]


def complete_refs(ctx, param, incomplete):
    from click.shell_completion import CompletionItem

    if ":" not in incomplete:
        return [CompletionItem(incomplete, type="file")]
    prefix, _, partial = incomplete.partition(":")
    try:
        target = endpoint(ctx) if not prefix else contexts.resolve(context=prefix)
        listing = Remote(target, timeout=3).client.files()
    except Exception:
        return []
    return [f"{prefix}:{item['name']}" for item in listing.get("files", []) if item["name"].startswith(partial)]


# -- Formatting ----------------------------------------------------------------


def size(value):
    return "-" if value is None else format_bytes(value)


def ratio(stored, original):
    return f"{stored / original:.1%}" if original else "-"


def plural(count, unit):
    return f"{count} {unit}{'' if count == 1 else 's'}"


def ago(timestamp, now=None):
    if not timestamp:
        return "-"
    seconds = max(0, int((time.time() if now is None else now) - timestamp))
    for unit, length in (("year", 31536000), ("month", 2592000), ("week", 604800), ("day", 86400),
                         ("hour", 3600), ("minute", 60), ("second", 2)):
        if seconds >= length:
            return plural(seconds // (length if unit != "second" else 1), unit) + " ago"
    return "just now"


def seconds(value):
    return f"{value:.1f}s" if value < 60 else format_duration(value)


def table(headers, rows):
    """Columns left aligned, three spaces apart."""
    rows = [[str(cell) for cell in row] for row in rows]
    widths = [max([len(str(header))] + [len(row[index]) for row in rows]) for index, header in enumerate(headers)]
    for row in [headers, *rows]:
        click.echo("   ".join(str(cell).ljust(width) for cell, width in zip(row, widths)).rstrip())


def print_json(value):
    click.echo(json.dumps(value, indent=2, ensure_ascii=False))


json_option = click.option("--json", "as_json", is_flag=True, help="Machine-readable JSON output")
quiet_option = click.option("-q", "--quiet", is_flag=True, help="Only print names")
progress_option = click.option(
    "--progress/--no-progress", default=None,
    help="Live progress, speed and ETA on stderr (default: when stderr is a terminal)")
workers_option = click.option("--workers", type=click.IntRange(1, 32), default=None,
                              help=WORKERS_HELP.format(what="local block encoders/decoders"))


class Duration(click.ParamType):
    """Seconds, or a number followed by s, m, h, d or w (at most 7 days)."""

    name = "duration"
    UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
    MAXIMUM = 7 * 86400

    def convert(self, value, param, ctx):
        if isinstance(value, int):
            seconds = value
        else:
            match = re.fullmatch(r"\s*(\d+)\s*([smhdw]?)\s*", str(value).lower())
            if not match:
                self.fail(f"'{value}' is not a duration such as 3600, 30m, 12h or 7d", param, ctx)
            seconds = int(match[1]) * self.UNITS[match[2] or "s"]
        if not 1 <= seconds <= self.MAXIMUM:
            self.fail("must be between 1s and 7d", param, ctx)
        return seconds


class Transfer:
    """Adapts ``progress(done, total)`` client callbacks to the progress line."""

    def __init__(self, operation, enabled):
        from ..core.progress import Progress

        self.progress = Progress
        self.operation = operation
        self.display = ProgressDisplay(click.get_text_stream("stderr"), counters=False) if enabled else None
        self.started = time.perf_counter()

    @property
    def callback(self):
        return None if self.display is None else self

    def __call__(self, done, total):
        self.display(self.progress(self.operation, done, done, 0, total, time.perf_counter() - self.started))

    @property
    def elapsed(self):
        return time.perf_counter() - self.started

    def finish(self):
        if self.display is not None:
            self.display.finish()


# -- Login and profiles ----------------------------------------------------------


def _read_key(api_key, api_key_stdin):
    if api_key and api_key_stdin:
        raise click.UsageError("--api-key and --api-key-stdin are mutually exclusive")
    if api_key:
        click.echo("Warning: --api-key on the command line is visible to other users and kept in the "
                   "shell history; prefer --api-key-stdin or the prompt.", err=True)
    if api_key_stdin:
        api_key = click.get_text_stream("stdin").read().strip()
        if not api_key:
            raise click.UsageError("no API key on stdin")
    return api_key or None


def _selected(ctx, known):
    """Name of the profile in use, ignoring --url and ARCHON_URL."""
    return (selected_profile(ctx) or os.environ.get("ARCHON_PROFILE") or os.environ.get("ARCHON_CONTEXT")
            or known.current)


def _override_warning(ctx):
    if os.environ.get("ARCHON_URL") and not selected_profile(ctx):
        click.echo("Warning: ARCHON_URL is set and overrides the current profile; unset it to use "
                   "profiles.", err=True)


@click.command()
@click.argument("url", required=False)
@click.option("-n", "--name", default=None,
              help="Profile name (default: the profile of this URL, else HOST[-PORT])")
@click.option("--api-key", default=None, help="API key (prefer --api-key-stdin or the prompt)")
@click.option("--api-key-stdin", is_flag=True, help="Read the API key from stdin")
@click.option("--ca-file", type=click.Path(exists=True, dir_okay=False), default=None,
              help="CA certificate (PEM) to trust for this service, e.g. its ca.pem")
@click.option("--description", default=None, help="Free text shown by 'archon profile list'")
@click.option("--use/--no-use", default=True, show_default=True, help="Make it the current profile")
def login(url, name, api_key, api_key_stdin, ca_file, description, use):
    """Check access to a service and save it as a profile.

    Without URL, logs in again to the current profile. The key is stored in
    the configuration file (mode 0600, see 'archon profile inspect').

    \b
    archon login https://archon.example.com        # asks for the API key if needed
    echo "$KEY" | archon login archon.example.com --api-key-stdin --name prod
    archon login http://127.0.0.1:8080 --name local
    """
    from ..client import ArchonHTTPError

    known = store()
    api_key = _read_key(api_key, api_key_stdin)
    if url is None:
        name = name or (known.current if known.current != contexts.DEFAULT_NAME else None)
        if name is None:
            raise click.UsageError("give the service URL (there is no current profile)")
        entry = known.get(name)
        url, ca_file = entry["url"], ca_file or entry.get("ca_file")
        description = description or entry.get("description")
    try:
        url = contexts.normalize_url(url)
        name = name or known.find_url(url) or contexts.name_for(url)
        contexts.check_name(name)
    except ValueError as error:
        raise click.BadParameter(str(error)) from error
    service = Remote(contexts.Endpoint(url, api_key, ca_file, name, "login"), timeout=30)
    try:
        account = service.client.account()
    except ArchonHTTPError as error:
        if error.status != 401 or api_key or not sys.stdin.isatty():
            raise click.ClickException(f"login to {url} failed: {error}") from error
        key = click.prompt("API key", hide_input=True).strip()
        service = Remote(dataclasses.replace(service.target, api_key=key), timeout=30)
        account = service("account")
    except _call_errors() as error:
        raise service.error(error) from error
    known.set(name, url, api_key=service.target.api_key, ca_file=ca_file, description=description)
    if use:
        known.use(name)
    known.save()
    click.echo(f"Logged in to {url} as '{account.get('account')}'")
    click.echo(f"Profile '{name}' saved" + (", now the current profile" if use else ""))


@click.command()
@click.argument("name", required=False, shell_complete=complete_contexts)
def logout(name):
    """Forget the API key saved for a profile (default: the current one)."""
    known = store()
    name = name or known.current
    if name == contexts.DEFAULT_NAME:
        raise click.ClickException("the default profile stores no credentials (unset ARCHON_API_KEY)")
    try:
        entry = known.get(name)
    except ValueError as error:
        raise click.ClickException(str(error)) from error
    if entry.pop("api_key", None) is None:
        click.echo(f"Not logged in to '{name}' ({entry['url']})")
        return
    known.save()
    click.echo(f"Removing login credentials for '{name}' ({entry['url']})")


class RenamingGroup(click.Group):
    """A group whose former command names still work, hidden, with a warning."""

    renamed = {}

    def get_command(self, ctx, name):
        new = self.renamed.get(name)
        if new is None:
            return super().get_command(ctx, name)
        command = self.get_command(ctx, new)
        return None if command is None else deprecated(command, ctx, name, new)


def deprecated(command, ctx, old, new):
    """A hidden copy of ``command`` that warns once that ``old`` is now ``new``."""
    alias = copy.copy(command)
    alias.hidden = True
    invoke = command.invoke
    path = ctx.command_path

    def warn_then_invoke(context):
        if not context.meta.get("archon.renamed"):
            context.meta["archon.renamed"] = True
            hint = ""
            if isinstance(command, RenamingGroup) and command.renamed:
                hint = " (" + ", ".join(f"{a} -> {b}" for a, b in command.renamed.items()) + ")"
            click.echo(f"Warning: '{path} {old}' is deprecated and will be removed in ARCHON 3.0; "
                       f"use '{path} {new}'{hint}.", err=True)
        return invoke(context)

    alias.invoke = warn_then_invoke
    return alias


class ProfileGroup(RenamingGroup):
    renamed = {"ls": "list", "create": "add", "rm": "remove"}


@click.group("profile", cls=ProfileGroup)
def profile_group():
    """Manage named services (profiles): URL, API key and CA certificate.

    \b
    archon profile list                     * marks the profile in use
    archon profile add lab --url http://10.0.0.5:8080
    archon profile use lab                  archon -p prod list: one command only
    """


def _context_rows(known, selected):
    default_url = os.environ.get("ARCHON_URL") or contexts.DEFAULT_URL
    rows = [{"name": contexts.DEFAULT_NAME, "current": selected == contexts.DEFAULT_NAME,
             "url": default_url, "api_key": contexts.mask(os.environ.get("ARCHON_API_KEY")),
             "ca_file": os.environ.get("ARCHON_CA_FILE"),
             "description": "ARCHON_URL, else the local service"}]
    for name, entry in sorted(known.contexts.items()):
        rows.append({"name": name, "current": name == selected, "url": entry["url"],
                     "api_key": contexts.mask(entry.get("api_key")), "ca_file": entry.get("ca_file"),
                     "description": entry.get("description", "")})
    return rows


@profile_group.command("list")
@quiet_option
@json_option
@click.pass_context
def profile_list(ctx, quiet, as_json):
    """List profiles; * marks the one in use."""
    known = store()
    rows = _context_rows(known, _selected(ctx, known))
    if as_json:
        print_json(rows)
    elif quiet:
        for row in rows:
            click.echo(row["name"])
    else:
        table(["NAME", "URL", "API KEY", "DESCRIPTION"],
              [[row["name"] + (" *" if row["current"] else ""), row["url"],
                "yes" if row["api_key"] else "-", row["description"]] for row in rows])
    _override_warning(ctx)


@profile_group.command("add")
@click.argument("name")
@click.option("--url", required=True, help="Service URL, e.g. https://archon.example.com")
@click.option("--api-key", default=None, help="API key (prefer --api-key-stdin)")
@click.option("--api-key-stdin", is_flag=True, help="Read the API key from stdin")
@click.option("--ca-file", type=click.Path(exists=True, dir_okay=False), default=None,
              help="CA certificate (PEM) to trust for this service")
@click.option("--description", default=None)
@click.option("--use", is_flag=True, help="Also make it the current profile")
def profile_add(name, url, api_key, api_key_stdin, ca_file, description, use):
    """Save a service without contacting it (see 'archon login' to check access)."""
    known = store()
    if name in known:
        raise click.ClickException(f"profile '{name}' already exists (archon profile remove {name}, "
                                   f"or archon login --name {name} to update it)")
    try:
        known.set(name, url, api_key=_read_key(api_key, api_key_stdin), ca_file=ca_file,
                  description=description)
    except ValueError as error:
        raise click.BadParameter(str(error)) from error
    if use:
        known.use(name)
    known.save()
    click.echo(name)


@profile_group.command("use")
@click.argument("name", shell_complete=complete_contexts)
@click.pass_context
def profile_use(ctx, name):
    """Make NAME the current profile (default: back to ARCHON_URL or the local service)."""
    known = store()
    try:
        known.use(name)
    except ValueError as error:
        raise click.ClickException(str(error)) from error
    known.save()
    click.echo(name)
    click.echo(f'Current profile is now "{name}"', err=True)
    for variable in ("ARCHON_PROFILE", "ARCHON_CONTEXT"):
        if os.environ.get(variable):
            click.echo(f"Warning: {variable} is set and overrides the current profile.", err=True)
            break
    _override_warning(ctx)


@profile_group.command("remove")
@click.argument("names", nargs=-1, required=True, shell_complete=complete_contexts)
@click.option("-f", "--force", is_flag=True, help="Also remove the current profile")
def profile_remove(names, force):
    """Remove profiles and their saved credentials."""
    known = store()
    for name in names:
        if name == known.current and name != contexts.DEFAULT_NAME and not force:
            raise click.ClickException(f"profile '{name}' is in use; switch first "
                                       f"(archon profile use default) or use -f")
        try:
            known.remove(name)
        except ValueError as error:
            raise click.ClickException(str(error)) from error
    known.save()
    for name in names:
        click.echo(name)


@profile_group.command("show")
@click.pass_context
def profile_show(ctx):
    """Print the name of the profile in use."""
    click.echo(_selected(ctx, store()))
    _override_warning(ctx)


@profile_group.command("inspect")
@click.argument("names", nargs=-1, shell_complete=complete_contexts)
@click.pass_context
def profile_inspect(ctx, names):
    """Describe profiles as JSON (API keys are masked)."""
    known = store()
    rows = {row["name"]: row for row in _context_rows(known, _selected(ctx, known))}
    names = names or [_selected(ctx, known)]
    missing = [name for name in names if name not in rows]
    if missing:
        raise click.ClickException(f"profile '{missing[0]}' does not exist (see: archon profile list)")
    print_json([{**rows[name], "config_file": str(known.path)} for name in names])


# -- Files ------------------------------------------------------------------------


@contextmanager
def _store_source(source, name):
    """Yield (path or stream, stored name); a directory is sent as a TAR file."""
    if source == STDIO:
        if not name:
            raise click.UsageError("NAME is required when reading stdin")
        yield click.get_binary_stream("stdin"), name
        return
    if not os.path.exists(source):
        raise click.BadParameter(f"'{source}' does not exist", param_hint="SOURCE")
    if not os.path.isdir(source):
        base = os.path.basename(source)
        yield source, name or (base[:-len(".archon")] if base.endswith(".archon") else base)
        return
    import tarfile
    import tempfile

    directory = os.path.abspath(source)
    with tempfile.TemporaryDirectory(prefix=".archon-store-") as staging:
        archive = os.path.join(staging, os.path.basename(directory) + ".tar")
        with tarfile.open(archive, "w") as tar:
            tar.add(directory, arcname=os.path.basename(directory))
        yield archive, name or os.path.basename(archive)


def do_store(service, source, name, *, mode=None, codec=None, server_side=False, workers=None,
             no_clobber=False, progress=None, as_json=False, background=False):
    with _store_source(source, name) as (body, stored_name):
        transfer = Transfer("store", progress_enabled(progress))
        try:
            result = service("upload", body, stored_name, mode=mode, local=not (server_side or background),
                             codec=codec, workers=worker_count(workers),
                             if_none_match="*" if no_clobber else None, progress=transfer.callback,
                             background=background)
        except RemoteError as error:
            if error.status == 412:
                error.message = f"'{stored_name}' already exists on {service.target.url} (--no-clobber)"
            raise
        finally:
            transfer.finish()
    if as_json:
        print_json(result)
        return result
    if "status" in result:
        click.echo(f"{stored_name}: {size(result.get('received_bytes'))} received by {service.describe()} in "
                   f"{seconds(transfer.elapsed)}; compressing in the background as {result['id']}\n"
                   f"Follow it: archon jobs wait {result['id']}")
        return result
    verb = "created" if result.get("created") else "replaced"
    click.echo(f"{result['name']}: {size(result['size'])} -> {size(result['stored_size'])} "
               f"({ratio(result['stored_size'], result['size'])}), {plural(result['blocks'], 'block')}, "
               f"{verb} on {service.describe()} in {seconds(transfer.elapsed)}")
    return result


def do_restore(service, name, output_path=None, *, server_side=False, workers=None, progress=None):
    transfer = Transfer("restore", progress_enabled(progress))
    if output_path == STDIO:
        total = 0
        try:
            output = binary_stdout()
            for data in service.client.iter_download(name, local=not server_side, progress=transfer.callback,
                                                     workers=worker_count(workers)):
                output.write(data)
                total += len(data)
            output.flush()
        except BrokenPipeError as error:
            silence_closed_stdout(error)
            raise click.ClickException("output pipe closed") from error
        except Exception as error:
            raise service.error(error) from error
        finally:
            transfer.finish()
        click.echo(f"{name}: {size(total)} written to <stdout>"
                   + ("" if server_side else ", verified"), err=True)
        return total
    destination = output_path or name
    if os.path.isdir(destination):
        destination = os.path.join(destination, name)
    try:
        written = service("download", name, destination, local=not server_side, progress=transfer.callback,
                          workers=worker_count(workers))
    finally:
        transfer.finish()
    check = "decompressed by the service" if server_side else "every block verified here"
    click.echo(f"{name}: {size(written)} -> {destination} ({check}) in {seconds(transfer.elapsed)}")
    return written


_store_options = [
    click.option("-m", "--mode", type=click.Choice(MODES), default=None,
                 help="Compression mode (default balanced; boost is the strongest)"),
    click.option("--codec", type=click.Choice(CODECS), default=None,
                 help="Block codec (default auto: lzma in boost mode, else zstd when available)"),
    click.option("--server-side", is_flag=True, help="Send raw bytes; the service compresses"),
    click.option("-n", "--no-clobber", is_flag=True, help="Fail if NAME already exists"),
    workers_option,
    progress_option,
]


@click.command("store")
@click.argument("source", type=click.Path(allow_dash=True))
@click.argument("name", required=False)
@with_options(_store_options)
@click.option("-b", "--background", is_flag=True,
              help="Send raw bytes and return at once; the service compresses later (see archon jobs)")
@json_option
@click.pass_context
def store_file(ctx, source, name, mode, codec, server_side, no_clobber, workers, progress, background, as_json):
    """Compress SOURCE here and store it on the service.

    SOURCE is a file, a directory (stored as DIR.tar) or - for stdin (NAME is
    then required). An .archon archive is verified by the service and stored
    as is. NAME defaults to the file name.

    \b
    archon store rapport.pdf
    archon store ./site site-2026.tar -m ultra
    archon store film.mkv --background && archon jobs
    pg_dump shop | archon store - shop.sql
    """
    do_store(remote(ctx), source, name, mode=mode, codec=codec, server_side=server_side, workers=workers,
             no_clobber=no_clobber, progress=progress, as_json=as_json, background=background)


@click.command("restore")
@click.argument("name", shell_complete=complete_files)
@click.option("-o", "--output", "output_path", default=None,
              help="Destination file or directory, or - for stdout (default: ./NAME)")
@click.option("--server-side", is_flag=True, help="Let the service decompress (default: verify here)")
@workers_option
@progress_option
@click.pass_context
def restore_file(ctx, name, output_path, server_side, workers, progress):
    """Fetch NAME, verify every block here and restore it atomically.

    \b
    archon restore rapport.pdf -o ~/Documents/
    archon restore shop.sql -o - | psql shop
    """
    do_restore(remote(ctx), name, output_path, server_side=server_side, workers=workers, progress=progress)


_SORTS = {"name": (lambda item: (item["name"].casefold(), item["name"]), False), "size": (lambda item: item["size"], True),
          "time": (lambda item: item.get("modified") or 0, True),
          "ratio": (lambda item: item["stored_size"] / item["size"] if item["size"] else 1.0, False)}


@click.command("list")
@click.argument("patterns", nargs=-1)
@quiet_option
@click.option("-s", "--sort", "sort_key", type=click.Choice(list(_SORTS)), default="name", show_default=True,
              help="time and size: newest/largest first; ratio: best compressed first")
@json_option
@click.pass_context
def list_files(ctx, patterns, quiet, sort_key, as_json):
    """List stored files; PATTERNS are wildcards such as '*.mp4'."""
    listing = remote(ctx)("files")
    files = [item for item in listing.get("files", [])
             if not patterns or any(fnmatch.fnmatchcase(item["name"], pattern) for pattern in patterns)]
    key, reverse = _SORTS[sort_key]
    files.sort(key=key, reverse=reverse)
    if as_json:
        print_json({**listing, "files": files})
    elif quiet:
        for item in files:
            click.echo(item["name"])
    else:
        table(["NAME", "SIZE", "STORED", "RATIO", "BLOCKS", "MODIFIED"],
              [[item["name"], size(item["size"]), size(item["stored_size"]),
                ratio(item["stored_size"], item["size"]), item.get("blocks", "-"), ago(item.get("modified"))]
               for item in files])


@click.command("delete")
@click.argument("names", nargs=-1, required=True, shell_complete=complete_files)
@click.option("-f", "--force", is_flag=True, help="Ignore files that do not exist")
@click.pass_context
def delete_files(ctx, names, force):
    """Delete stored files; prints each deleted name."""
    service = remote(ctx)
    failed = False
    for name in names:
        try:
            service("delete", name)
        except RemoteError as error:
            if error.status == 404 and force:
                continue
            if error.status is None:
                raise
            click.echo(f"Error: {name}: {error.message}", err=True)
            failed = True
            continue
        click.echo(name)
    sys.exit(1 if failed else 0)


@click.command("transfer")
@click.argument("source", shell_complete=complete_refs)
@click.argument("destination", shell_complete=complete_refs)
@with_options(_store_options)
@click.pass_context
def transfer_files(ctx, source, destination, mode, codec, server_side, no_clobber, workers, progress):
    """Transfer files between this machine and services, or between services.

    A stored file is :NAME (selected service) or PROFILE:NAME; an empty NAME
    keeps the source name; - is stdin or stdout. Between two services the
    archive is copied as is (no recompression) and verified by the target.

    \b
    archon transfer rapport.pdf :           store as rapport.pdf
    archon transfer prod:rapport.pdf ./     restore, verified here
    archon transfer prod:shop.sql backup:   service to service
    archon transfer :notes.txt -            to stdout
    """
    known = store()
    origin, target = parse_ref(source, known), parse_ref(destination, known)
    if origin is None and target is None:
        raise click.UsageError("SOURCE or DESTINATION must be a stored file: :NAME or PROFILE:NAME "
                               "(write ./a:b for a local file with a colon)")
    if origin is not None and not origin[1]:
        raise click.UsageError("the source needs a file name: :NAME or PROFILE:NAME")
    if origin is None:
        name = target[1] or None
        if source == STDIO and not name:
            raise click.UsageError("give the stored name when copying from stdin: - :NAME")
        do_store(remote_for(ctx, target[0]), source, name, mode=mode, codec=codec, server_side=server_side,
                workers=workers, no_clobber=no_clobber, progress=progress)
    elif target is None:
        do_restore(remote_for(ctx, origin[0]), origin[1], destination, server_side=server_side, workers=workers,
                progress=progress)
    else:
        _copy_between(remote_for(ctx, origin[0]), origin[1], remote_for(ctx, target[0]),
                      target[1] or origin[1], no_clobber=no_clobber, progress=progress)


def _copy_between(origin, name, target, new_name, *, no_clobber, progress):
    import tempfile

    with tempfile.TemporaryDirectory(prefix=".archon-transfer-") as staging:
        archive = os.path.join(staging, "copy.archon")
        transfer = Transfer("fetch", progress_enabled(progress))
        try:
            origin("download_archive", name, archive, progress=transfer.callback)
        finally:
            transfer.finish()
        do_store(target, archive, new_name, no_clobber=no_clobber, progress=progress)


@click.command("link")
@click.argument("name", shell_complete=complete_files)
@click.option("--ttl", type=Duration(), default="1h", show_default=True,
              help="Validity: seconds, or 30m, 12h, 7d (at most 7 days)")
@click.option("--player", is_flag=True, help="Link to the web player instead of the file")
@json_option
@click.pass_context
def link_file(ctx, name, ttl, player, as_json):
    """Print a signed link to NAME that works without credentials until it expires."""
    service = remote(ctx)
    link = service("link", name, ttl)
    base = re.match(r"[a-z]+://[^/]+", service.target.url)[0]
    urls = {key: base + link[f"{key}_path" if key else "path"] for key in ("", "archive", "player")
            if link.get(f"{key}_path" if key else "path")}
    if as_json:
        print_json({"name": name, "url": urls.get(""), "archive_url": urls.get("archive"),
                    "player_url": urls.get("player"), "expires": link.get("expires")})
        return
    click.echo(urls["player" if player else ""])
    expires = time.strftime("%Y-%m-%d %H:%M", time.localtime(link["expires"])) if link.get("expires") else "?"
    click.echo(f"Valid until {expires}; anyone with this link can read '{name}'.", err=True)


# -- Service ----------------------------------------------------------------------


@click.command("usage")
@json_option
@click.pass_context
def usage(ctx, as_json):
    """Show the space used and saved on the service, and the quota."""
    service = remote(ctx)
    account = service("account")
    files = service("files").get("files", []) if account.get("storage", True) else []
    original = sum(item["size"] for item in files)
    stored = sum(item["stored_size"] for item in files)
    quota = account.get("quota_bytes")
    used = account.get("used_bytes", stored)
    report = {"account": account.get("account"), "files": len(files), "original_bytes": original,
              "stored_bytes": stored, "saved_bytes": original - stored, "used_bytes": used,
              "quota_bytes": quota, "quota_used": round(used / quota, 4) if quota else None}
    if as_json:
        print_json(report)
        return
    table(["ACCOUNT", "FILES", "SIZE", "STORED", "SAVED", "QUOTA", "USE%"],
          [[report["account"], len(files), size(original), size(stored),
            f"{size(original - stored)} ({ratio(original - stored, original)})" if original else "-",
            size(quota) if quota else "unlimited", f"{used / quota:.1%}" if quota else "-"]])


def _limits(limits):
    names = {"max_upload_bytes": "upload", "max_output_bytes": "output", "max_account_bytes": "account"}
    parts = [f"{label} {size(limits[key]) if limits.get(key) else 'unlimited'}" for key, label in names.items()]
    seconds = limits.get("max_processing_seconds")
    parts.append(f"time {seconds:g}s" if seconds else "time unlimited")
    return ", ".join(parts)


@click.command("status")
@json_option
@click.pass_context
def status(ctx, as_json):
    """Describe the service: version, modes, codecs, limits and features."""
    service = remote(ctx)
    details = service("info")
    target = service.target
    if as_json:
        print_json({"url": target.url, "profile": target.context, "context": target.context,
                    "source": target.source, "server": details})
        return
    live = details.get("live") or {}
    rows = [
        ("Profile", f"{target.context or '-'} ({target.source})"),
        ("Server", target.url),
        (" Version", details.get("version")),
        (" Protocol", details.get("protocol")),
        (" Edition", f"{details.get('edition')} ({', '.join(details.get('features', []))})"),
        (" Auth", details.get("auth")),
        (" Storage", "yes" if details.get("storage") else "no"),
        (" Web UI", "yes" if details.get("ui") else "no"),
        (" Modes", f"{', '.join(details.get('modes', []))} (default {details.get('default_mode')})"),
        (" Codecs", f"{', '.join(details.get('codecs', []))} (default {details.get('default_codec')})"),
        (" Block size", f"{size(details.get('block_size'))} ({size(details.get('min_block_size'))} "
                        f"to {size(details.get('max_block_size'))})"),
        (" Limits", _limits(details.get("limits") or {})),
        (" Live", (f"enabled, {live.get('max_channels')} channels, {live.get('max_subscribers')} viewers "
                   f"each, segments {', '.join(live.get('segments', []))}") if live.get("enabled")
         else "disabled"),
    ]
    for label, value in rows:
        click.echo(f"{label + ':':<13} {value}")


@click.command("version")
@json_option
@click.pass_context
def version(ctx, as_json):
    """Show client, platform and server versions."""
    import platform

    installed = editions.edition()
    client = {"version": __version__, "edition": installed.name, "distribution": installed.distribution,
              "python": platform.python_version(), "os": sys.platform, "arch": platform.machine()}
    server, error = None, None
    if editions.has("transfer"):
        try:
            service = Remote(endpoint(ctx), timeout=10)
            server = {"url": service.target.url, "profile": service.target.context,
                      "context": service.target.context, **service("info")}
        except click.ClickException as failure:
            error = failure.message
    else:
        error = editions.missing_message("transfer", "Talking to a service")
    if as_json:
        print_json({"client": client, "server": server, "error": error})
    else:
        click.echo("Client:")
        click.echo(f" Version:     {client['version']}")
        click.echo(f" Edition:     {client['edition']} ({client['distribution']})")
        click.echo(f" Python:      {client['python']}")
        click.echo(f" OS/Arch:     {client['os']}/{client['arch']}")
        click.echo("")
        if server:
            where = f" (profile {server['profile']})" if server.get("profile") else ""
            click.echo(f"Server: {server['url']}{where}")
            click.echo(f" Version:     {server.get('version')}")
            click.echo(f" Protocol:    {server.get('protocol')}")
            click.echo(f" Edition:     {server.get('edition')}")
        else:
            click.echo(f"Server: {error}")
    if server is None and editions.has("transfer"):
        sys.exit(1)


@click.command("channels")
@quiet_option
@json_option
@click.pass_context
def channels(ctx, quiet, as_json):
    """List your live channels: viewers, rates, ratio, state."""
    listing = remote(ctx)("live_channels")
    channels = listing.get("channels", [])
    if as_json:
        print_json(listing)
    elif quiet:
        for channel in channels:
            click.echo(channel["name"])
    else:
        table(["NAME", "TYPE", "VIEWERS", "IN", "RATE", "RATIO", "STARTED", "STATUS"],
              [[channel["name"], channel.get("media_type") or "-", channel.get("subscribers", 0),
                size(channel.get("input_bytes")), f"{size(channel.get('input_rate') or 0)}/s",
                f"{channel['ratio']:.1%}" if channel.get("ratio") is not None else "-",
                ago(channel.get("created")),
                f"ended ({channel.get('end') or 'stopped'})" if channel.get("closed") else "live"]
               for channel in channels])


# -- Local tools --------------------------------------------------------------------


def verify_archive(path, workers=None):
    """Decode ``path`` (or - for stdin) completely; return (original size, blocks, archive size)."""
    from ..codec import Decompressor

    decompressor = Decompressor(workers=worker_count(workers))
    source = click.get_binary_stream("stdin") if path == STDIO else open(path, "rb")
    try:
        while True:
            data = source.read(1 << 20)
            if not data:
                break
            for _block in decompressor.iter_decompress(data, wait=False):
                pass
        decompressor.flush()
    finally:
        decompressor.close()
        if path != STDIO:
            source.close()
    return decompressor.output_bytes, decompressor.blocks, decompressor.input_bytes


@click.command()
@click.argument("targets", nargs=-1, required=True, shell_complete=complete_refs)
@click.option("-q", "--quiet", is_flag=True, help="No output: only the exit status")
@workers_option
@click.pass_context
def verify(ctx, targets, quiet, workers):
    """Check archives completely: every block checksum and the archive digest.

    TARGET is an archive file, - (stdin), or a stored file (:NAME or
    PROFILE:NAME) that its service verifies. The exit status is 1 if any
    target fails, so it fits cron jobs and CI.
    """
    failed = False
    for target in targets:
        try:
            reference = None if target == STDIO else parse_ref(target)
            if reference is None:
                original, blocks, stored = verify_archive(target, workers)
            else:
                report = remote_for(ctx, reference[0])("file_info", reference[1], verify=True)
                original, blocks, stored = report["size"], report["blocks"], report["stored_size"]
        except click.ClickException as error:
            failed = True
            if not quiet:
                click.echo(f"{target}: FAILED: {error.message}", err=True)
            continue
        except (OSError, ValueError) as error:
            failed = True
            if not quiet:
                click.echo(f"{target}: FAILED: {error}", err=True)
            continue
        if not quiet:
            click.echo(f"{target}: OK, {size(original)} in {plural(blocks, 'block')}, archive {size(stored)} "
                       f"({ratio(stored, original)})")
    sys.exit(1 if failed else 0)


@click.command()
@click.argument("shell", type=click.Choice(["bash", "zsh", "fish"]))
@click.pass_context
def completion(ctx, shell):
    """Print the shell completion script.

    \b
    bash: echo 'source <(archon completion bash)' >> ~/.bashrc
    zsh:  echo 'source <(archon completion zsh)' >> ~/.zshrc
    fish: archon completion fish > ~/.config/fish/completions/archon.fish
    """
    from click.shell_completion import get_completion_class

    script = get_completion_class(shell)(ctx.find_root().command, {}, "archon", "_ARCHON_COMPLETE")
    click.echo(script.source())


def inspect_stored(ctx, target):
    """``archon inspect :NAME``: the service's description of a stored file, or False."""
    reference = parse_ref(target)
    if reference is None:
        return False
    print_json(remote_for(ctx, reference[0])("file_info", reference[1]))
    return True


COMMANDS = [login, logout, profile_group, store_file, restore_file, list_files, delete_files, transfer_files,
            link_file, usage, status, version, channels, verify, completion]

# ARCHON 2.4 names (hidden aliases until 3.0).
RENAMED = {"push": "store", "pull": "restore", "ls": "list", "rm": "delete", "cp": "transfer",
           "share": "link", "df": "usage", "info": "status", "ps": "channels", "context": "profile"}
