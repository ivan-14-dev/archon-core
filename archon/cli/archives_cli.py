"""``archon extract`` and ``archon convert``: archives made by other tools."""

import json
import os
import sys
import time
from pathlib import Path

import click

from ..core.progress import Progress
from ._common import WORKERS_HELP, progress_enabled
from .progress_display import ProgressDisplay, format_bytes

PASSWORD_ENV = "ARCHON_ARCHIVE_PASSWORD"
_ATTEMPTS = 3


class _Live:
    """Feeds archive bytes read to a one-line progress display (stderr)."""

    def __init__(self, archive, enabled):
        from .. import archives

        self.display = ProgressDisplay(click.get_text_stream("stderr"), counters=False) if enabled else None
        self.total = sum(os.path.getsize(part) for part in archives.volumes(archive))
        self.done = 0
        self.started = time.perf_counter()

    def __call__(self, done):
        if self.display is None:
            return
        if done is not None:
            self.done = done
        self.display(Progress("extract", self.done, self.done, 0, self.total,
                              time.perf_counter() - self.started))

    def clear(self):
        if self.display is not None and self.display.drawn:
            stream = self.display.stream
            stream.write("\r" + " " * self.display.drawn + "\r")
            stream.flush()
            self.display.drawn = 0


def _interactive():
    return sys.stdin.isatty() and click.get_text_stream("stderr").isatty()


def _with_password(archive, password, operation):
    """Run ``operation(password)``; on a terminal, ask for the password
    of an encrypted archive (again after a wrong one)."""
    from .. import archives

    for attempt in range(_ATTEMPTS + 1):
        try:
            return operation(password)
        except archives.PasswordRequired as error:
            if not _interactive() or attempt == _ATTEMPTS:
                if not error.wrong:
                    raise archives.PasswordRequired(
                        f"{error}: use --password or {PASSWORD_ENV}") from None
                raise
            if error.wrong:
                click.echo("Wrong password.", err=True)
            password = click.prompt(f"Password for {Path(archive).name}", hide_input=True, err=True)
    raise AssertionError("unreachable")


def _date(mtime):
    if mtime is None:
        return " " * 16
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(mtime))
    except (OverflowError, OSError, ValueError):
        return " " * 16


def _print_listing(archive, listing):
    from .. import archives

    click.echo(f"{archive}: {archives.describe(listing.format)} ({listing.backend})")
    click.echo(f"{'Size':>12}  {'Modified':<16}  Name")
    files = total = 0
    for entry in listing.entries:
        if entry.kind == "dir":
            size, name = "", entry.name.rstrip("/") + "/"
        elif entry.kind in ("symlink", "hardlink"):
            # 7z keeps a link's target in its compressed data: not read for a listing.
            kind = "symbolic link" if entry.kind == "symlink" else "hard link"
            size, name = "", f"{entry.name} -> {entry.link}" if entry.link else f"{entry.name} ({kind})"
        else:
            size, name = "" if entry.size is None else f"{entry.size:,}", entry.name
            files += entry.kind == "file"
            total += entry.size or 0
        marker = "*" if entry.encrypted else " "
        click.echo(f"{size:>12} {marker}{_date(entry.mtime)}  {name}")
    encrypted = any(entry.encrypted for entry in listing.entries)
    click.echo(f"{files} file(s), {total:,} bytes ({format_bytes(total)})"
               + ("; * encrypted" if encrypted else ""))


def _result(archive, result):
    return {"archive": str(archive), "output": None if result.output is None else str(result.output),
            "format": result.format, "backend": result.backend, "files": result.files,
            "bytes": result.bytes, "skipped": result.skipped}


def _destination_for(archive, output):
    return Path(output) if output else Path(archive).resolve().parent


@click.command("extract")
@click.argument("paths", metavar="ARCHIVE...", nargs=-1, type=click.Path(exists=True, dir_okay=False))
@click.option("-o", "--output", "output", type=click.Path(file_okay=False),
              help="Destination folder (default: the archive's folder)")
@click.option("-p", "--password", envvar=PASSWORD_ENV, default=None,
              help=f"Password of encrypted archives (env {PASSWORD_ENV}; asked on a terminal otherwise)")
@click.option("-l", "--list", "listing", is_flag=True, help="List the contents, extract nothing")
@click.option("-t", "--test", "testing", is_flag=True, help="Read and check everything, write nothing")
@click.option("--overwrite", is_flag=True, help="Replace a file of the same name (folders never are)")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output (a JSON array)")
@click.option("--backends", is_flag=True, help="Show what this installation can open, then exit")
@click.option("--progress/--no-progress", default=None,
              help="Live progress on stderr (default: when stderr is a terminal)")
def extract_command(paths, output, password, listing, testing, overwrite, as_json, backends, progress):
    """Extract archives made by other tools: zip, rar, 7z, tar (.gz .bz2 .xz .zst),
    gz, bz2, xz, zst, cab, iso...

    \b
    A single top-level entry lands as is in the destination; several are
    gathered in a folder named after the archive (photos.zip -> photos/).
    Existing names are kept: the result becomes "name (1)". Paths that
    leave the destination and links pointing outside it are refused.
    rar, encrypted 7z and less common formats need libarchive (built into
    macOS and Windows) or 7-Zip / unrar: see --backends.
    """
    from .. import archives

    if backends:
        found = archives.backends()
        if as_json:
            click.echo(json.dumps([{"name": name, "detail": detail} for name, detail in found], indent=2))
        else:
            for name, detail in found:
                click.echo(f"{name:<18} {detail}")
        return
    if not paths:
        raise click.UsageError("give at least one ARCHIVE (or --backends)")
    if listing and testing:
        raise click.UsageError("--list and --test cannot be combined")
    show_progress = progress_enabled(progress) and not as_json and not listing
    reports, failed = [], 0
    for path in paths:
        live = _Live(path, show_progress)
        try:
            if listing:
                found = _with_password(path, password, lambda secret: archives.entries(path, password=secret))
                if as_json:
                    reports.append({"archive": path, "format": found.format, "backend": found.backend,
                                    "entries": [entry.as_dict() for entry in found.entries]})
                else:
                    _print_listing(path, found)
                continue
            if testing:
                result = _with_password(path, password,
                                        lambda secret: archives.test(path, password=secret, progress=live))
                live.clear()
                message = (f"OK: {path} ({archives.describe(result.format)}, {result.files} file(s), "
                           f"{format_bytes(result.bytes)}; {result.backend})")
            else:
                destination = _destination_for(path, output)
                result = _with_password(path, password, lambda secret: archives.extract(
                    path, destination, password=secret, overwrite=overwrite, progress=live))
                live.clear()
                message = (f"Extracted: {result.output} ({result.files} file(s), {format_bytes(result.bytes)}; "
                           f"{archives.describe(result.format)} via {result.backend})")
                if result.skipped:
                    message += f"; {result.skipped} skipped (special files or links)"
            if as_json:
                reports.append(_result(path, result))
            else:
                click.echo(message)
        except (archives.ArchiveError, OSError) as error:
            live.clear()
            failed += 1
            if as_json:
                reports.append({"archive": path, "error": str(error), "kind": type(error).__name__})
            else:
                click.echo(f"{'Test' if testing else 'Listing' if listing else 'Extraction'} failed: "
                           f"{path}: {error}", err=True)
        except KeyboardInterrupt:
            live.clear()
            click.echo("Interrupted.", err=True)
            sys.exit(130)
    if as_json:
        click.echo(json.dumps(reports, indent=2))
    sys.exit(1 if failed else 0)


@click.command("convert")
@click.argument("paths", metavar="ARCHIVE...", nargs=-1, required=True,
                type=click.Path(exists=True, dir_okay=False))
@click.option("-o", "--output", "output", type=click.Path(file_okay=False),
              help="Destination folder (default: the archive's folder)")
@click.option("-m", "--mode", type=click.Choice(["fast", "balanced", "ultra", "boost"]), default="balanced",
              show_default=True)
@click.option("-p", "--password", envvar=PASSWORD_ENV, default=None,
              help=f"Password of encrypted archives (env {PASSWORD_ENV})")
@click.option("--codec", type=click.Choice(["auto", "zstd", "zlib", "lzma"]), default=None)
@click.option("--workers", type=click.IntRange(1, 32), default=None,
              help=WORKERS_HELP.format(what="block encoders"))
@click.option("--progress/--no-progress", default=None,
              help="Live progress on stderr (default: when stderr is a terminal)")
def convert_command(paths, output, mode, password, codec, workers, progress):
    """Re-pack zip, rar, 7z, tar.gz... archives as ARCHON files.

    \b
    The contents are extracted to a temporary folder next to the result,
    then compressed: photos.zip -> photos.tar.archon (a single file inside
    gives file.ext.archon). The original archive is kept.
    """
    import tempfile

    from .. import archives
    from .archon_cli import ArchonCLI

    failed = 0
    for path in paths:
        destination = _destination_for(path, output)
        destination.mkdir(parents=True, exist_ok=True)
        live = _Live(path, progress_enabled(progress))
        try:
            with tempfile.TemporaryDirectory(prefix=".archon-", dir=destination) as work:
                result = _with_password(path, password, lambda secret: archives.extract(
                    path, work, password=secret, progress=live))
                live.clear()
                suffix = ".tar.archon" if result.output.is_dir() else ".archon"
                target = destination / f"{result.output.name}{suffix}"
                if os.path.lexists(target):
                    raise FileExistsError(f"{target} already exists")
                click.echo(f"Extracted {result.files} file(s), {format_bytes(result.bytes)} "
                           f"({archives.describe(result.format)} via {result.backend}); compressing...")
                if not ArchonCLI().compress(str(result.output), str(target), mode, workers=workers,
                                            progress=progress_enabled(progress), codec=codec):
                    failed += 1
                    continue
            before, after = os.path.getsize(path), os.path.getsize(target)
            change = f"{after / before:.1%} of the original archive" if before else "empty"
            click.echo(f"Converted: {path} ({format_bytes(before)}) -> {target} ({format_bytes(after)}, {change})")
        except (archives.ArchiveError, OSError) as error:
            live.clear()
            failed += 1
            click.echo(f"Conversion failed: {path}: {error}", err=True)
    sys.exit(1 if failed else 0)


COMMANDS = [extract_command, convert_command]
