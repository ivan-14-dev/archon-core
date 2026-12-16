"""ARCHON command-line interface."""

import json
import os
import sys
import time
from pathlib import Path
from typing import Optional

import click

from .. import __version__, editions
from ..core.archon_core import ArchonEngine, CompressionMode
from ..utils.file_io import atomic_binary_writer
from . import archives_cli, integration_cli, shortcuts
from ._common import AUTO_WORKERS, STDIO
from ._common import WORKERS_HELP as _WORKERS_HELP
from ._common import binary_stdout as _binary_stdout
from ._common import progress_enabled as _progress_enabled
from ._common import silence_closed_stdout as _silence_closed_stdout
from ._common import version_message as _version_message
from ._common import workers as _workers
from .progress_display import ProgressDisplay


class ArchonCLI:
    """``-`` as input reads stdin; as output (or by default for stdin input) it
    writes stdout. Status lines then go to stderr so stdout carries only data.
    """

    def __init__(self):
        self.engine = ArchonEngine()

    def _configure(self, **settings):
        if settings.get("max_threads", 0) is None and "ARCHON_MAX_THREADS" not in os.environ:
            settings["max_threads"] = AUTO_WORKERS
        settings = {name: value for name, value in settings.items() if value is not None}
        if settings:
            self.engine = ArchonEngine({**self.engine.config, **settings})

    @staticmethod
    def _display(progress):
        return ProgressDisplay(click.get_text_stream("stderr")) if progress else None

    def compress(self, input_path: str, output_path: Optional[str] = None,
                 mode: str = "balanced", benchmark: bool = False,
                 block_size: Optional[int] = None, workers: Optional[int] = None,
                 *, progress: bool = False, codec: Optional[str] = None) -> bool:
        display = self._display(progress)
        try:
            self._configure(default_block_size=block_size, max_threads=workers, codec=codec)
            mode = CompressionMode(mode)
            to_stdout = output_path == STDIO or (output_path is None and input_path == STDIO)
            if input_path == STDIO:
                if benchmark:
                    raise ValueError("--benchmark requires a file or directory input")
                started = time.perf_counter()
                source = click.get_binary_stream("stdin")
                if to_stdout:
                    stats = self._compress_to_stdout(source, mode, display)
                else:
                    with atomic_binary_writer(output_path) as destination:
                        stats = self.engine.compress_stream(source, destination, mode, progress=display)
                self._report(stats["original_size"], stats["compressed_size"],
                             output_path, started, to_stdout)
                return True
            if benchmark and to_stdout:
                raise ValueError("--benchmark cannot be combined with stdout output")
            source = Path(input_path)
            if not source.exists():
                raise FileNotFoundError(input_path)
            if not to_stdout:
                output_path = output_path or input_path + (".tar.archon" if source.is_dir() else ".archon")
            if source.is_dir():
                self._compress_directory(input_path, None if to_stdout else output_path,
                                         mode, benchmark, display)
            else:
                if benchmark:
                    self._benchmark_single_file(input_path, mode)
                started = time.perf_counter()
                if to_stdout:
                    with source.open("rb") as stream:
                        stats = self._compress_to_stdout(stream, mode, display)
                    size, compressed_size = stats["original_size"], stats["compressed_size"]
                else:
                    result = self.engine.compress(source, mode, output_path, progress=display)
                    size, compressed_size = result.original_size, result.get_compressed_size()
                self._report(size, compressed_size, output_path, started, to_stdout)
            return True
        except Exception as error:
            if display:
                display.finish()
            _silence_closed_stdout(error)
            click.echo(f"Compression failed: {error}", err=True)
            return False

    def _compress_to_stdout(self, source, mode, display):
        output = _binary_stdout()
        stats = self.engine.compress_stream(source, output, mode, progress=display)
        output.flush()
        return stats

    @staticmethod
    def _report(size, compressed_size, output_path, started, to_stdout):
        ratio = f"{compressed_size / size:.2%}" if size else "N/A (empty)"
        click.echo(f"Compressed {size:,} -> {compressed_size:,} bytes; ratio {ratio}", err=to_stdout)
        click.echo(f"Output: {'<stdout>' if to_stdout else output_path}; "
                   f"time: {time.perf_counter() - started:.2f}s", err=to_stdout)

    def _compress_directory(self, directory_path: str, output_path: Optional[str],
                            mode: str, benchmark: bool, display=None):
        """Archive as TAR; restoration deliberately never extracts members.

        ``output_path`` None writes the archive to stdout.
        """
        import tarfile
        import tempfile

        directory = Path(directory_path).resolve()
        with tempfile.TemporaryDirectory(prefix=".archon-") as temporary_directory:
            temporary_tar = Path(temporary_directory) / "directory.tar"
            excluded = {Path(temporary_directory).resolve()}
            if output_path is not None:
                excluded.add(Path(output_path).resolve())

            def include(member):
                path = directory.parent / member.name
                return None if path.resolve() in excluded else member

            with tarfile.open(temporary_tar, mode="w") as archive:
                archive.add(directory, arcname=directory.name, filter=include)
            if benchmark:
                self._benchmark_single_file(temporary_tar, mode)
            if output_path is None:
                with temporary_tar.open("rb") as stream:
                    self._compress_to_stdout(stream, CompressionMode(mode), display)
            else:
                self.engine.compress(temporary_tar, CompressionMode(mode), output_path, progress=display)
        to_stdout = output_path is None
        click.echo(f"Compressed directory: {'<stdout>' if to_stdout else output_path}", err=to_stdout)
        click.echo("Decompression returns a TAR file; members are never extracted automatically.",
                   err=to_stdout)

    def decompress(self, input_path: str, output_path: Optional[str] = None,
                   max_output_bytes: Optional[int] = None, max_blocks: Optional[int] = None,
                   max_processing_seconds: Optional[float] = None,
                   *, workers: Optional[int] = None, progress: bool = False) -> bool:
        """Files are published atomically after full verification. With stdout,
        data is written as decoded (like ``gzip -dc``): on a late integrity
        failure the exit status is 1 and the partial output must be discarded.
        """
        display = self._display(progress)
        try:
            to_stdout = output_path == STDIO or (output_path is None and input_path == STDIO)
            if not to_stdout:
                output_path = output_path or (
                    input_path[:-7] if input_path.endswith(".archon") else input_path + ".decompressed"
                )
                if not output_path:
                    raise ValueError("an output path is required")
            self._configure(max_output_bytes=max_output_bytes, max_blocks=max_blocks,
                            max_processing_seconds=max_processing_seconds, max_threads=workers)
            if to_stdout:
                output = _binary_stdout()
                if input_path == STDIO:
                    stats = self.engine.decompress_stream(
                        click.get_binary_stream("stdin"), output, progress=display)
                else:
                    with open(input_path, "rb") as source:
                        stats = self.engine.decompress_stream(source, output, progress=display)
                output.flush()
                click.echo(f"Decompressed: <stdout> ({stats['original_size']:,} bytes)", err=True)
                return True
            if input_path == STDIO:
                with atomic_binary_writer(output_path) as destination:
                    self.engine.decompress_stream(
                        click.get_binary_stream("stdin"), destination, progress=display)
            else:
                self.engine.decompress(input_path, output_path, progress=display)
            click.echo(f"Decompressed: {output_path} ({os.path.getsize(output_path):,} bytes)")
            return True
        except Exception as error:
            if display:
                display.finish()
            _silence_closed_stdout(error)
            click.echo(f"Decompression failed: {error}", err=True)
            return False

    def inspect(self, input_path: str) -> bool:
        from ..streaming.stream_io import ArchonStreamIO

        try:
            info = ArchonStreamIO().get_file_info(input_path)
            click.echo("ARCHON inspection")
            click.echo(f"Blocks: {info['block_count']}")
            click.echo(f"Original size: {info['original_size']:,} bytes")
            click.echo(f"Archive size: {info['file_size']:,} bytes")
            return True
        except Exception as error:
            click.echo(f"Inspection failed: {error}", err=True)
            return False

    def benchmark(self, test_path: str, mode: str = "balanced") -> bool:
        try:
            CompressionMode(mode)
            if not os.path.exists(test_path):
                raise FileNotFoundError(test_path)
            if os.path.isdir(test_path):
                self._benchmark_directory(test_path, mode)
            else:
                self._benchmark_single_file(test_path, mode)
            return True
        except Exception as error:
            click.echo(f"Benchmark failed: {error}", err=True)
            return False

    def _benchmark_single_file(self, file_path: str, mode: str):
        """Benchmark a real disk-backed round trip and compare bounded chunks."""
        import tempfile

        with open(file_path, "rb") as original, \
                tempfile.TemporaryFile() as compressed, \
                tempfile.TemporaryFile() as restored:
            started = time.perf_counter()
            self.engine.compress_stream(original, compressed, CompressionMode(mode))
            compression_time = time.perf_counter() - started
            compressed_size = compressed.tell()
            compressed.seek(0)
            started = time.perf_counter()
            self.engine.decompress_stream(compressed, restored)
            decompression_time = time.perf_counter() - started
            original.seek(0)
            restored.seek(0)
            size = 0
            while True:
                expected = original.read(1024 * 1024)
                actual = restored.read(1024 * 1024)
                if expected != actual:
                    raise ValueError("round-trip verification failed")
                size += len(expected)
                if not expected:
                    break
        ratio = f"{compressed_size / size:.2%}" if size else "N/A (empty)"
        click.echo(f"{file_path}: round-trip verified; {size:,} -> {compressed_size:,} bytes; ratio {ratio}")
        click.echo(f"Compression: {compression_time:.4f}s; decompression: {decompression_time:.4f}s")
        return size, compressed_size, compression_time + decompression_time

    def _benchmark_directory(self, directory_path: str, mode: str):
        count = 0

        def fail(error):
            raise error

        for root, _, files in os.walk(directory_path, onerror=fail):
            for name in files:
                self._benchmark_single_file(os.path.join(root, name), mode)
                count += 1
        click.echo(f"Verified {count} files")


class _EditionGroup(shortcuts.RenamingGroup):
    """Lists only the commands of the installed edition; the others explain where they are.

    The names of ARCHON 2.4 (``shortcuts.RENAMED``) still resolve, hidden.
    """

    renamed = shortcuts.RENAMED

    def list_commands(self, ctx):
        return [name for name in super().list_commands(ctx)
                if name not in editions.COMMANDS or editions.has(editions.COMMANDS[name])]

    def get_command(self, ctx, name):
        command = super().get_command(ctx, name)
        feature = editions.COMMANDS.get(name)
        if command is None or feature is None or name in self.renamed or editions.has(feature):
            return command
        message = editions.missing_message(feature, f"'archon {name}'")

        @click.command(name, hidden=True, add_help_option=False,
                       context_settings={"ignore_unknown_options": True, "allow_extra_args": True})
        def unavailable():
            raise click.ClickException(message)

        return unavailable

    # Help is edition dependent; it is computed only when shown (editions.has
    # costs imports that small 'archon compress' runs should not pay).
    def format_help_text(self, ctx, formatter):
        super().format_help_text(ctx, formatter)
        if editions.has("transfer"):
            rows = [("login https://archon.example.com", "save a service as a profile"),
                    ("store FILE / restore NAME", "compress and store / fetch, verify, restore"),
                    ("list / delete NAME", "stored files"),
                    ("transfer FILE :  /  prod:NAME .", "between this machine and services"),
                    ("link NAME --ttl 1d", "signed link without credentials"),
                    ("token create --name 'user-42-*'", "scoped token for an application"),
                    ("store FILE --background / jobs", "compressed later by the service"),
                    ("usage / status / version" + (" / channels" if editions.has("live") else ""),
                     "space saved, service, versions" + (", live" if editions.has("live") else "")),
                    ("verify ARCHIVE|:NAME", "full integrity check (exit status)")]
            formatter.write_paragraph()
            width = max(len(command) for command, _ in rows)
            with formatter.indentation():
                formatter.write_text("\b\nEveryday use:\n" + "\n".join(
                    f"  archon {command:<{width}}  {purpose}" for command, purpose in rows))

    def format_options(self, ctx, formatter):
        if not editions.has("transfer"):
            for param in self.params:
                param.hidden = param.name in _CONNECTION_PARAMS
        super().format_options(ctx, formatter)


_CONNECTION_PARAMS = (*shortcuts.PROFILE_PARAMS, "url", "api_key", "ca_file")


@click.group(cls=_EditionGroup)
@click.version_option(__version__, "-V", "--version", message=_version_message())
@shortcuts.with_options(shortcuts.profile_options)
@shortcuts.with_options(shortcuts.connection_options)
def cli(profile_name, context_name, url, api_key, ca_file):
    """ARCHON lossless compression and streaming."""


for _command in shortcuts.COMMANDS + integration_cli.COMMANDS + archives_cli.COMMANDS:
    cli.add_command(_command)



@cli.command("edition")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output")
def edition_command(as_json):
    """Show the installed edition and the features it includes."""
    info = editions.describe()
    if as_json:
        click.echo(json.dumps(info, indent=2))
        return
    click.echo(f"{_version_message()}: {info['description']}")
    for feature in editions.FEATURES.values():
        if feature.name in info["features"]:
            click.echo(f"  + {feature.name:<9} {feature.description}")
        else:
            needed = editions.lowest_edition(feature.name)
            click.echo(f"  - {feature.name:<9} (edition {needed.name}: pip install {needed.distribution})")
    native = info["native"]
    if native["available"]:
        click.echo(f"Native codec: archon-native {native['version']} (zstd {native['zstd']}; "
                   f"encodes {', '.join(native['encodes'])}, decodes {', '.join(native['decodes'])})")
    else:
        click.echo(f"Native codec: {native['reason']}")


_progress_option = click.option(
    "--progress/--no-progress", default=None,
    help="Live progress, speed and ETA on stderr (default: when stderr is a terminal)")


@cli.command()
@click.argument("input_path")
@click.option("-o", "--output", "output_path", help="Output file, or - for stdout")
@click.option("-m", "--mode", type=click.Choice(["fast", "balanced", "ultra", "boost"]), default="balanced",
              help="boost: strongest (lzma 9e, per-block filters, 8 MiB blocks), slow to compress")
@click.option("-b", "--benchmark", is_flag=True)
@click.option("--block-size", type=click.IntRange(1, 8388608), default=None)
@click.option("--workers", type=click.IntRange(1, 32), default=None,
              help=_WORKERS_HELP.format(what="block encoders"))
@click.option("--codec", type=click.Choice(["auto", "zstd", "zlib", "lzma"]), default=None,
              help="Block codec (default auto: lzma in boost mode, else zstd when available, "
                   "else zlib; env ARCHON_CODEC)")
@_progress_option
def compress(input_path, output_path, mode, benchmark, block_size, workers, codec, progress):
    """Compress a file, directory (restores as TAR) or - (stdin)."""
    sys.exit(0 if ArchonCLI().compress(
        input_path, output_path, mode, benchmark, block_size, workers,
        progress=_progress_enabled(progress), codec=codec) else 1)


@cli.command()
@click.argument("input_path")
@click.option("-o", "--output", "output_path",
              help="Output file (no automatic TAR extraction), or - for stdout")
@click.option("--max-output-bytes", type=click.IntRange(0, 2**63 - 1), default=None)
@click.option("--max-blocks", type=click.IntRange(0, 2**63 - 1), default=None)
@click.option("--max-processing-seconds", type=click.FloatRange(0.001, 86400), default=None)
@click.option("--workers", type=click.IntRange(1, 32), default=None,
              help=_WORKERS_HELP.format(what="block verifiers/decoders"))
@_progress_option
@click.pass_context
def decompress(context, input_path, output_path, max_output_bytes, max_blocks, max_processing_seconds,
               workers, progress):
    """Decompress an archive (or - for stdin) to a file or stdout.

    zip, rar, 7z, tar.gz... files are extracted instead (archon extract).
    """
    foreign = _foreign_format(input_path) if output_path != STDIO else None
    if foreign:
        from .. import archives

        click.echo(f"{input_path} is a {archives.describe(foreign)} archive, not an ARCHON file: "
                   "extracting it (archon extract).", err=True)
        context.invoke(archives_cli.extract_command, paths=(input_path,), output=output_path, progress=progress)
    sys.exit(0 if ArchonCLI().decompress(
        input_path, output_path, max_output_bytes, max_blocks, max_processing_seconds,
        workers=workers, progress=_progress_enabled(progress)) else 1)


def _foreign_format(path):
    """The format of an archive made by another tool, or None."""
    if path == STDIO or not os.path.isfile(path):
        return None
    from .. import archives

    try:
        found = archives.detect(path)
    except OSError:
        return None
    return None if found in (None, "archon") else found


@cli.command()
@click.argument("input_path")
@click.pass_context
def inspect(context, input_path):
    """Validate and inspect a container, or describe a stored file (:NAME, CONTEXT:NAME) as JSON."""
    if shortcuts.inspect_stored(context, input_path):
        return
    sys.exit(0 if ArchonCLI().inspect(input_path) else 1)


@cli.command()
@click.argument("test_path")
@click.option("-m", "--mode", type=click.Choice(["fast", "balanced", "ultra", "boost"]), default="balanced",
              help="boost: strongest (lzma 9e, per-block filters, 8 MiB blocks), slow to compress")
def benchmark(test_path, mode):
    """Benchmark and verify compression/decompression."""
    sys.exit(0 if ArchonCLI().benchmark(test_path, mode) else 1)


@cli.command()
@click.argument("files", nargs=-1, type=click.Path(exists=True, dir_okay=False))
@click.option("--corpus-bytes", type=click.IntRange(1, 8388608), default=262144, show_default=True)
@click.option("--iterations", type=click.IntRange(1, 100), default=3, show_default=True)
@click.option("--warmup", type=click.IntRange(0, 10), default=1, show_default=True)
@click.option("--seed", type=click.IntRange(0, 2**32 - 1), default=42, show_default=True)
@click.option("--block-size", type=click.IntRange(1, 8388608), default=1048576, show_default=True)
@click.option("--workers", type=click.IntRange(1, 32), default=1, show_default=True)
@click.option("--start", type=click.IntRange(0, 16777216), default=None)
@click.option("--end", type=click.IntRange(0, 16777216), default=None)
@click.option("-o", "--output", "output_path", type=click.Path(dir_okay=False),
              help="Atomic JSON report file; default is clean JSON on stdout")
def compare(files, corpus_bytes, iterations, warmup, seed, block_size, workers,
            start, end, output_path):
    """Compare seeded data and optional FILES against stdlib codecs (not 7-Zip)."""
    from ..utils.comparative_benchmark import run_comparison, write_report

    try:
        if output_path:
            for source in files:
                ArchonEngine._check_destination(source, output_path)
        report = run_comparison(
            corpus_bytes=corpus_bytes, iterations=iterations, warmup=warmup, seed=seed,
            block_size=block_size, workers=workers, files=files, start=start, end=end)
        if output_path:
            write_report(report, output_path, files)
        else:
            click.echo(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))
    except Exception as error:
        raise click.ClickException(str(error)) from error


@cli.command()
@click.argument("paths", nargs=-1, type=click.Path(exists=True))
@click.option("--self-test", is_flag=True, help="Check the installation without opening a window")
def desktop(paths, self_test):
    """Open the desktop application, optionally with PATHS queued."""
    from ..desktop.app import main

    code = main([*paths, *(["--self-test"] if self_test else [])])
    if code:
        raise SystemExit(code)


@cli.command()
@click.argument("file_path")
@click.option("--port", type=click.IntRange(0, 65535), default=8080)
@click.option("--host", default="localhost")
@click.option("--content-type", default=None,
              help="Media type for /media (default: guessed from NAME.EXT.archon)")
@click.option("--index", "index_path", type=click.Path(exists=True, dir_okay=False),
              help="Sidecar from 'archon index' for /media instead of an in-memory index")
def serve(file_path, port, host, content_type, index_path):
    """Serve a player page (/), seekable media with HTTP Range (/media), /stream and /info."""
    from ..api.streaming_api import start_local_server

    try:
        start_local_server(file_path, port, host, content_type=content_type, index_path=index_path)
    except Exception as error:
        raise click.ClickException(str(error)) from error


@cli.command()
@click.argument("file_path")
@click.option("-o", "--output", "index_path", type=click.Path(dir_okay=False),
              help="Sidecar destination; default: FILE_PATH.aidx")
@click.option("--max-output-bytes", type=click.IntRange(0, 2**63 - 1), default=None)
@click.option("--max-blocks", type=click.IntRange(0, 2**63 - 1), default=None)
@click.option("--max-processing-seconds", type=click.FloatRange(0.001, 86400), default=None)
def index(file_path, index_path, max_output_bytes, max_blocks, max_processing_seconds):
    """Fully verify an archive and atomically build an optional range sidecar."""
    from ..core.resource_limits import ResourceLimits
    from ..format.range_index import build_index

    try:
        limits = ResourceLimits(max_output_bytes, max_blocks, max_processing_seconds)
        stats = build_index(file_path, index_path, limits)
        click.echo(json.dumps({"verification": "full", **stats}, sort_keys=True))
    except Exception as error:
        raise click.ClickException(str(error)) from error


@cli.command()
@click.argument("file_path")
@click.option("--start", type=int, default=0, help="Inclusive decompressed byte offset")
@click.option("--end", type=int, default=None, help="Exclusive decompressed byte offset")
@click.option("--block-size", type=int, default=4096)
@click.option("--verification", type=click.Choice(["full", "selected"]), default="full",
              help="Selected verifies only indexed blocks; unread corruption is not detected")
@click.option("--index", "index_path", type=click.Path(exists=True, dir_okay=False),
              help="Required sidecar for selected-block verification")
@click.option("--max-output-bytes", type=click.IntRange(0, 2**63 - 1), default=None)
@click.option("--max-blocks", type=click.IntRange(0, 2**63 - 1), default=None)
@click.option("--max-processing-seconds", type=click.FloatRange(0.001, 86400), default=None)
def stream(file_path, start, end, block_size, verification, index_path,
           max_output_bytes, max_blocks, max_processing_seconds):
    """Write decompressed bytes to stdout (errors go to stderr)."""
    from ..api.streaming_api import stream_file
    from ..core.resource_limits import ResourceLimits

    try:
        limits = ResourceLimits(max_output_bytes, max_blocks, max_processing_seconds)
        if verification == "selected":
            if index_path is None:
                raise ValueError("--verification selected requires --index")
            click.echo("Verification: selected blocks only; unread corruption is not detected.", err=True)
        output = click.get_binary_stream("stdout")
        for chunk in stream_file(
                file_path, start, end, block_size,
                verification=verification, index_path=index_path, limits=limits):
            output.write(chunk)
        output.flush()
    except KeyboardInterrupt:
        click.echo("Streaming interrupted", err=True)
        sys.exit(130)
    except Exception as error:
        raise click.ClickException(str(error)) from error


_LOOPBACK = ("localhost", "::1", "[::1]")


def _service_overrides(**options):
    """Keep only options given on the command line; limits accept 'none'."""
    from ..web.config import parse_value

    overrides = {}
    for name, value in options.items():
        if value is None or value == ():
            continue
        if name.startswith("max_"):
            value = parse_value(name, value)
        overrides[name] = value
    return overrides


_service_config_options = [
    click.option("--config", "config_path", type=click.Path(exists=True, dir_okay=False),
                 help="TOML or JSON config file (default: $ARCHON_CONFIG)"),
    click.option("--storage", "storage_dir", type=click.Path(file_okay=False),
                 help="Storage directory; enables /v1/files (env ARCHON_STORAGE_DIR)"),
    click.option("--keys-file", type=click.Path(dir_okay=False),
                 help="API keys file (default: STORAGE/.archon-keys)"),
]


_tls_options = [
    click.option("--tls-cert", type=click.Path(exists=True, dir_okay=False), default=None,
                 help="Serve HTTPS with this PEM certificate chain (reloaded when it changes)"),
    click.option("--tls-key", type=click.Path(exists=True, dir_okay=False), default=None,
                 help="PEM private key (if not in --tls-cert)"),
    click.option("--tls-auto/--no-tls-auto", default=None,
                 help="HTTPS with an automatic local certificate authority (needs openssl)"),
    click.option("--tls-dir", type=click.Path(file_okay=False), default=None,
                 help="Where --tls-auto keeps its files (default STORAGE/.archon-tls)"),
    click.option("--tls-host", "tls_hostnames", multiple=True,
                 help="Extra host name or IP for the automatic certificate (repeatable)"),
]


def _with_options(options):
    def decorate(function):
        for option in reversed(options):
            function = option(function)
        return function
    return decorate


@cli.group()
def service():
    """HTTP service: REST API v1, optional web UI, optional accounts.

    Every option can also come from a config file or ARCHON_* environment
    variables (see docs/http-api-v1.rst).
    """


@service.command("run")
@_with_options(_service_config_options)
@click.option("--host", default=None, help="Bind address (default 127.0.0.1)")
@click.option("--port", type=click.IntRange(0, 65535), default=None, help="Port (default 8080)")
@click.option("--ui/--no-ui", default=None, help="Serve the web interface at /")
@click.option("--auth", type=click.Choice(["none", "api-keys", "oidc"]), default=None,
              help="none: open service; api-keys: every request needs a key; "
                   "oidc: OpenID Connect sign-in (console) + provider tokens + API keys")
@click.option("--oidc-issuer", default=None,
              help="OpenID provider URL, e.g. https://sso.example.com/realms/acme")
@click.option("--oidc-client-id", default=None,
              help="Client registered for ARCHON (secret: ARCHON_OIDC_CLIENT_SECRET or config file)")
@click.option("--oidc-redirect-uri", default=None,
              help="Fixed callback URL (default: <this service>/auth/callback)")
@click.option("--admin", "admin_accounts", multiple=True,
              help="Administrator account (repeatable; API key or OIDC user name)")
@click.option("--admin-role", "oidc_admin_roles", multiple=True,
              help="Provider role that makes its holders administrators (repeatable)")
@click.option("--admin-group", "oidc_admin_groups", multiple=True,
              help="Provider group that makes its members administrators (repeatable)")
@click.option("--console-access", type=click.Choice(["users", "admins"]), default=None,
              help="Who may open the web console: every signed-in user, or administrators only")
@click.option("--cors", "cors_origins", multiple=True, help="Allowed browser origin (repeatable, * for any)")
@click.option("--mode", "default_mode", type=click.Choice(["fast", "balanced", "ultra", "boost", "streaming"]),
              default=None, help="Default compression mode")
@click.option("--max-upload-bytes", default=None, help="Request body limit, or none")
@click.option("--max-output-bytes", default=None, help="Decompressed output limit, or none")
@click.option("--max-account-bytes", default=None, help="Stored bytes per account, or none")
@click.option("--max-processing-seconds", default=None, help="Time limit per request, or none")
@click.option("--quiet/--access-log", default=None, help="Disable the access log")
@click.option("--store", "store_url", default=None, metavar="URL",
              help="Default store 'main': s3://bucket/prefix?endpoint=...&region=..., or a directory "
                   "(credentials: ARCHON_STORE_MAIN_ACCESS_KEY/_SECRET_KEY, AWS_* or an AWS profile)")
@click.option("--files-dir", type=click.Path(file_okay=False), default=None,
              help="Folder of the store 'local' (default STORAGE/files)")
@click.option("--state-dir", type=click.Path(file_okay=False), default=None,
              help="Folder of the service databases: keys, link secret, audit, identities (default STORAGE)")
@click.option("--audit-file", type=click.Path(dir_okay=False), default=None,
              help="Security journal (default STATE/.archon-audit.jsonl)")
@click.option("--identities-file", type=click.Path(dir_okay=False), default=None,
              help="Identities seen (default STATE/.archon-identities.json)")
@click.option("--jobs-dir", type=click.Path(file_okay=False), default=None,
              help="Background uploads waiting for compression (default STATE/.archon-jobs)")
@click.option("--job-workers", type=click.IntRange(1, 32), default=None,
              help="Threads compressing background uploads (default 2)")
@click.option("--max-token-seconds", default=None,
              help="Longest lifetime of an integration token (default 604800, 7 days)")
@click.option("--webhook-url", default=None, metavar="URL",
              help="Receives signed events: file.stored, file.deleted, job.completed, job.failed "
                   "(secret: ARCHON_WEBHOOK_SECRET or config file, else derived)")
@_with_options(_tls_options)
@click.option("--hsts-seconds", type=click.IntRange(0), default=None,
              help="Send Strict-Transport-Security over HTTPS (0: off)")
@click.option("--proxy-headers/--no-proxy-headers", default=None,
              help="Trust X-Forwarded-Proto from a reverse proxy terminating HTTPS")
def service_run(config_path, **options):
    """Run the service (built-in multithreaded HTTP/1.1 server, HTTP or HTTPS)."""
    from ..web import ServiceConfig, create_app, serve, tls_from_config

    try:
        config = ServiceConfig.load(config_path, **_service_overrides(**options))
        tls = tls_from_config(config)
        app = create_app(config)
    except Exception as error:
        raise click.ClickException(str(error)) from error
    if config.auth == "none" and config.host not in _LOOPBACK and not config.host.startswith("127."):
        click.echo(f"Warning: listening on {config.host} without authentication; "
                   "use --auth api-keys, --auth oidc or a reverse proxy with access control.", err=True)

    def ready(server):
        host = f"[{config.host}]" if ":" in config.host else config.host
        stores = "off" if app.storage is None else ", ".join(
            name + ("*" if name == app.storage.default else "") for name in app.storage.stores)
        click.echo(f"ARCHON service on {server.scheme}://{host}:{server.server_port}/ "
                   f"(edition: {editions.current()}, ui: {'on' if config.ui else 'off'}, "
                   f"auth: {app.auth_mode}, stores: {stores})", err=True)
        if app.oidc is not None:
            admins = ", ".join([*config.admin_accounts, *(f"role:{role}" for role in config.oidc_admin_roles),
                                *(f"group:{group}" for group in config.oidc_admin_groups),
                                *config.oidc_admin_emails]) or "none (set --admin, --admin-role or --admin-group)"
            click.echo(f"OpenID Connect: {config.oidc_issuer} (client {config.oidc_client_id}); "
                       f"administrators: {admins}; console: {config.console_access}", err=True)
        if tls is not None:
            click.echo(f"TLS certificate {tls.cert} ({tls.fingerprint})", err=True)
            if tls.ca:
                click.echo(f"Clients trust the local authority {tls.ca} "
                           f"(archon remote --ca-file, curl --cacert, or the system/browser store)", err=True)

    try:
        serve(app, config.host, config.port, quiet=config.quiet, ready=ready,
              tls=tls, hsts_seconds=config.hsts_seconds)
    except OSError as error:
        raise click.ClickException(str(error)) from error


@service.command("tls")
@_with_options(_service_config_options)
@_with_options(_tls_options)
@click.option("--host", default=None, help="Bind address the certificate must cover")
def service_tls(config_path, **options):
    """Create or renew the HTTPS certificate now and describe it (JSON).

    Without --tls-cert, uses the automatic local authority (as --tls-auto).
    """
    from ..web import ServiceConfig, tls_from_config

    try:
        overrides = _service_overrides(**options)
        if "tls_cert" not in overrides:
            overrides.setdefault("tls_auto", True)
        config = ServiceConfig.load(config_path, **overrides)
        tls = tls_from_config(config)
        if tls is None:
            raise ValueError("HTTPS is disabled (--no-tls-auto without --tls-cert)")
        details = tls.describe()
    except Exception as error:
        raise click.ClickException(str(error)) from error
    click.echo(json.dumps(details, indent=2))


@service.command("health")
@click.option("--config", "config_path", type=click.Path(exists=True, dir_okay=False),
              help="TOML or JSON config file (default: $ARCHON_CONFIG)")
@click.option("--timeout", type=click.FloatRange(0.1, 60), default=4, show_default=True)
def service_health(config_path, timeout):
    """Probe the local service; exit 0 if healthy (container/orchestrator checks).

    Reads the same config as `service run`, so it follows its port and HTTP/HTTPS.
    """
    import ssl
    import urllib.request

    from ..web import ServiceConfig

    try:
        config = ServiceConfig.load(config_path)
    except Exception as error:
        raise click.ClickException(str(error)) from error
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(config.host, config.host)
    host = f"[{host}]" if ":" in host else host
    url = f"{'https' if config.tls else 'http'}://{host}:{config.port}/v1/health"
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE  # liveness of the local process, not its identity
    try:
        with urllib.request.urlopen(url, timeout=timeout, context=context) as response:
            status = json.load(response).get("status")
    except Exception as error:
        raise click.ClickException(f"{url}: {error}") from error
    if status != "ok":
        raise click.ClickException(f"{url}: status {status!r}")
    click.echo(f"{url}: ok")


@service.command("audit")
@_with_options(_service_config_options)
@click.option("--limit", "-n", type=click.IntRange(1, 100000), default=50, show_default=True)
@click.option("--event", default=None, help="Only this event (login, login_refused, key_added, ...)")
@click.option("--account", default=None, help="Only this account")
@click.option("--json", "as_json", is_flag=True, help="JSON lines instead of a table")
def service_audit(config_path, storage_dir, keys_file, limit, event, account, as_json):
    """Show the security journal: sign-ins, refusals, API keys, stored files, links."""
    from ..web.identity import AuditLog

    config = _load_service_config(config_path, storage_dir=storage_dir)
    if config.effective_audit_file is None:
        raise click.ClickException("Set --storage (or ARCHON_STORAGE_DIR, ARCHON_AUDIT_FILE): the journal lives there")
    journal = AuditLog(path=config.effective_audit_file)
    for entry in reversed(journal.recent(limit, event, account and account.lower())):
        if as_json:
            click.echo(json.dumps(entry, ensure_ascii=False))
            continue
        when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(entry.get("time", 0)))
        details = " ".join(f"{key}={value}" for key, value in entry.items()
                           if key not in ("time", "event", "account", "ip"))
        click.echo(f"{when}  {entry.get('event', '?'):<14} {entry.get('account') or '-':<20} "
                   f"{entry.get('ip') or '-':<15} {details}".rstrip())


def _load_service_config(config_path, **options):
    """Service configuration plus the database paths saved by 'service storage paths'."""
    from ..web import ServiceConfig
    from ..web.storage_http import apply_saved_paths

    try:
        return apply_saved_paths(ServiceConfig.load(config_path, **_service_overrides(**options)))
    except Exception as error:
        raise click.ClickException(str(error)) from error


def _key_store(config_path, storage_dir, keys_file):
    from ..web import ApiKeyStore

    config = _load_service_config(config_path, storage_dir=storage_dir, keys_file=keys_file)
    if config.effective_keys_file is None:
        raise click.ClickException("Set --keys-file or --storage (or ARCHON_KEYS_FILE / ARCHON_STORAGE_DIR)")
    return ApiKeyStore(config.effective_keys_file)


@service.command("add-key")
@click.argument("account")
@_with_options(_service_config_options)
def service_add_key(account, config_path, storage_dir, keys_file):
    """Create an API key for ACCOUNT and print it (shown only once)."""
    store = _key_store(config_path, storage_dir, keys_file)
    try:
        token = store.add(account)
    except ValueError as error:
        raise click.ClickException(str(error)) from error
    click.echo(f"New key for account '{account.lower()}' (store it now, it cannot be shown again):", err=True)
    click.echo(token)


@service.command("list-keys")
@_with_options(_service_config_options)
def service_list_keys(config_path, storage_dir, keys_file):
    """List accounts and their number of keys."""
    for account, count in sorted(_key_store(config_path, storage_dir, keys_file).accounts().items()):
        click.echo(f"{account}\t{count}")


@service.command("revoke-key")
@click.argument("account")
@_with_options(_service_config_options)
def service_revoke_key(account, config_path, storage_dir, keys_file):
    """Revoke every key of ACCOUNT (stored files are kept)."""
    removed = _key_store(config_path, storage_dir, keys_file).revoke(account)
    click.echo(f"Revoked {removed} key(s) for '{account.lower()}'", err=True)
    sys.exit(0 if removed else 1)


# -- archon service storage --------------------------------------------------

_storage_options = [
    click.option("--config", "config_path", type=click.Path(exists=True, dir_okay=False),
                 help="TOML or JSON config file (default: $ARCHON_CONFIG)"),
    click.option("--storage", "storage_dir", type=click.Path(file_okay=False),
                 help="Storage directory of the service (env ARCHON_STORAGE_DIR)"),
    click.option("--store", "store_url", default=None, metavar="URL", help="Same as 'service run --store'"),
    click.option("--files-dir", type=click.Path(file_okay=False), default=None,
                 help="Same as 'service run --files-dir'"),
]


def _storage_admin(config_path, storage_dir=None, store_url=None, files_dir=None):
    """The service storage settings, edited offline (a running service reloads them)."""
    from ..web import ServiceConfig
    from ..web.storage_http import StorageRoutes, apply_saved_paths
    from ..web.config import STATE_PATHS

    class Admin(StorageRoutes):
        def __init__(self, config):
            self._explicit_paths = frozenset(name for name in STATE_PATHS if getattr(config, name) is not None)
            self.config = apply_saved_paths(config)
            self._init_storage()

    try:
        config = ServiceConfig.load(config_path, **_service_overrides(
            storage_dir=storage_dir, store_url=store_url, files_dir=files_dir))
        admin = Admin(config)
    except Exception as error:
        raise click.ClickException(str(error)) from error
    if admin._settings.path is None:
        raise click.ClickException("Set --storage (or ARCHON_STORAGE_DIR): the storage settings live there")
    return admin


def _storage_options_kv(pairs):
    options = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or not key.strip():
            raise click.BadParameter(f"expected KEY=VALUE, got {pair!r}", param_hint="-o")
        options[key.strip().replace("-", "_")] = value
    return options


def _storage_change(admin, **changes):
    try:
        return admin.update_storage(changes)
    except (ValueError, OSError) as error:
        raise click.ClickException(str(error)) from error


def _print_probe(label, result):
    if result.get("ok"):
        click.echo(f"{label}: ok (write {result['write_ms']} ms, read {result['read_ms']} ms, "
                   f"total {result['total_ms']} ms)")
        return True
    click.echo(f"{label}: FAILED - {result.get('error')}", err=True)
    return False


def _console_routes(admin):
    return [route for route in admin.storage_description()["routes"] if route["editable"]]


@service.group("storage")
def service_storage():
    """Stores (local folders, S3-compatible object storage), routing rules, database paths.

    Settings are saved in STORAGE/.archon-storage.json (mode 0600) and picked
    up by a running service within seconds; the web console (Administration >
    Stockage) and the admin API edit the same file. Prefer credentials in
    ARCHON_STORE_<NAME>_ACCESS_KEY / _SECRET_KEY (or AWS_*, an AWS profile)
    over saved secrets.
    """


@service_storage.command("show")
@_with_options(_storage_options)
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output (secrets hidden)")
def storage_show(config_path, storage_dir, store_url, files_dir, as_json):
    """Show stores, routing rules and database paths."""
    admin = _storage_admin(config_path, storage_dir, store_url, files_dir)
    state = admin.storage_description()
    if as_json:
        click.echo(json.dumps(state, indent=2, ensure_ascii=False))
        return
    click.echo(f"Settings: {state['settings_file']}")
    click.echo("STORES")
    for store in state["stores"]:
        description = store.get("description") or {}
        where = description.get("url") or description.get("path") or (store.get("definition") or {}).get("url", "")
        flags = [store["source"]] + (["default"] if store["default"] else []) + (
            ["ERROR: " + store["error"]] if "error" in store else [])
        flags = " ".join(flags)
        click.echo(f"  {store['name']:<14} {description.get('kind', '?'):<7} {where}  [{flags}]")
    click.echo("ROUTES (first match wins, else the default store)")
    if not state["routes"]:
        click.echo("  (none)")
    number = 0
    for route in state["routes"]:
        label = "  code" if not route["editable"] else f"  {(number := number + 1):>4}"
        click.echo(f"{label}  account={route['account']} name={route['name']} media={route['media']} "
                   f"-> {route['store']}")
    click.echo("PATHS")
    for item in state["paths"]:
        note = " (set by configuration)" if item["locked"] else (
            f" (saved: {item['saved']})" if item["saved"] and item["saved"] != item["value"] else "")
        click.echo(f"  {item['name']:<16} {item['value'] or '-'}{note}")
    if state["restart_required"]:
        click.echo("Restart the service to apply the saved paths.", err=True)


@service_storage.command("add")
@click.argument("name")
@click.argument("url")
@_with_options(_storage_options)
@click.option("-o", "--option", "pairs", multiple=True, metavar="KEY=VALUE",
              help="endpoint, region, path_style, redirect, part_size, verify, ca_file, profile, timeout, "
                   "access_key... (repeatable)")
@click.option("--ask-secret", is_flag=True, help="Prompt for the access and secret keys (saved 0600)")
@click.option("--default", "make_default", is_flag=True, help="New files go to this store")
@click.option("--create-bucket", is_flag=True, help="Create the S3 bucket if it does not exist")
@click.option("--test/--no-test", default=True, show_default=True, help="Write, read and delete a test object")
def storage_add(name, url, config_path, storage_dir, store_url, files_dir, pairs, ask_secret, make_default,
                create_bucket, test):
    """Add (or replace) the store NAME at URL.

    \b
    URL examples:
      s3://archon-media/prod?endpoint=https://s3.eu-west-3.amazonaws.com&region=eu-west-3
      s3://archon?endpoint=http://127.0.0.1:9000&path_style=true      (MinIO, Ceph, Garage...)
      /mnt/nas/archon                                                 (local or mounted folder)
    """
    from ..storage import open_backend

    admin = _storage_admin(config_path, storage_dir, store_url, files_dir)
    definition = {"url": url, **_storage_options_kv(pairs)}
    if ask_secret:
        definition["access_key"] = click.prompt("Access key")
        definition["secret_key"] = click.prompt("Secret key", hide_input=True)
    if create_bucket:
        try:
            backend = open_backend(url, name=name, **{key: value for key, value in definition.items()
                                                      if key != "url"})
            if hasattr(backend, "ensure_bucket"):
                created = backend.ensure_bucket()
                click.echo(f"Bucket {backend.bucket}: {'created' if created else 'exists'}", err=True)
        except Exception as error:
            raise click.ClickException(f"create bucket: {error}") from error
    if test and not _print_probe(name, admin.test_store({"name": name, **definition})):
        raise click.ClickException("store not saved (fix it or use --no-test)")
    stores = admin._settings.load()["stores"]
    stores[name] = definition
    changes = {"stores": stores}
    if make_default:
        changes["default"] = name
    state = _storage_change(admin, **changes)
    click.echo(f"Store '{name}' saved (default store: {state['default']})", err=True)


@service_storage.command("remove")
@click.argument("name")
@_with_options(_storage_options)
def storage_remove(name, config_path, storage_dir, store_url, files_dir):
    """Remove a store and its routes (its files stay where they are: migrate first)."""
    admin = _storage_admin(config_path, storage_dir, store_url, files_dir)
    data = admin._settings.load()
    if name not in data["stores"]:
        raise click.ClickException(f"No console store '{name}' (configuration and code stores are fixed)")
    data["stores"].pop(name)
    routes = [route for route in data["routes"] if route.get("store") != name]
    _storage_change(admin, stores=data["stores"], routes=routes,
                    default=None if data["default"] == name else data["default"])
    click.echo(f"Store '{name}' removed", err=True)


@service_storage.command("default")
@click.argument("name", required=False)
@_with_options(_storage_options)
def storage_default(name, config_path, storage_dir, store_url, files_dir):
    """Store of new files when no rule matches (no NAME: back to main/local)."""
    admin = _storage_admin(config_path, storage_dir, store_url, files_dir)
    state = _storage_change(admin, default=name)
    click.echo(f"Default store: {state['default']}", err=True)


@service_storage.group("route")
def storage_route():
    """Routing rules: which store receives a new file (first match wins)."""


@storage_route.command("add")
@click.argument("store")
@_with_options(_storage_options)
@click.option("--account", default="*", show_default=True, help="Account pattern (shell-style: team-*)")
@click.option("--name", "name_pattern", default="*", show_default=True, help="File name pattern (*.mp4)")
@click.option("--media", default="*", show_default=True, help="Media type pattern (video/*)")
@click.option("--at", "position", type=click.IntRange(1), default=None, help="Position (default: last)")
def route_add(store, config_path, storage_dir, store_url, files_dir, account, name_pattern, media, position):
    """Send files matching every pattern to STORE."""
    admin = _storage_admin(config_path, storage_dir, store_url, files_dir)
    routes = [{key: route[key] for key in ("store", "account", "name", "media")} for route in _console_routes(admin)]
    rule = {"store": store, "account": account, "name": name_pattern, "media": media}
    routes.insert(len(routes) if position is None else position - 1, rule)
    _storage_change(admin, routes=routes)
    click.echo(f"Route saved: account={account} name={name_pattern} media={media} -> {store} "
               f"(existing files: 'archon service storage migrate')", err=True)


@storage_route.command("remove")
@click.argument("number", type=click.IntRange(1))
@_with_options(_storage_options)
def route_remove(number, config_path, storage_dir, store_url, files_dir):
    """Remove the console route NUMBER (see 'service storage show')."""
    admin = _storage_admin(config_path, storage_dir, store_url, files_dir)
    routes = [{key: route[key] for key in ("store", "account", "name", "media")} for route in _console_routes(admin)]
    if number > len(routes):
        raise click.ClickException(f"No route {number} ({len(routes)} console routes)")
    routes.pop(number - 1)
    _storage_change(admin, routes=routes)
    click.echo(f"Route {number} removed", err=True)


@service_storage.command("test")
@click.argument("target")
@_with_options(_storage_options)
@click.option("-o", "--option", "pairs", multiple=True, metavar="KEY=VALUE", help="Options for a URL")
def storage_test(target, config_path, storage_dir, store_url, files_dir, pairs):
    """Check a saved store (NAME) or a URL: write, ranged read, delete."""
    admin = _storage_admin(config_path, storage_dir, store_url, files_dir)
    body = {"url": target, **_storage_options_kv(pairs)} if "/" in target or ":" in target else {"store": target}
    if not _print_probe(target, admin.test_store(body)):
        sys.exit(1)


@service_storage.command("migrate")
@_with_options(_storage_options)
@click.option("--account", default=None, help="Only this account")
@click.option("--apply", "apply_moves", is_flag=True, help="Move the files (default: only show the plan)")
def storage_migrate(config_path, storage_dir, store_url, files_dir, account, apply_moves):
    """Move files to the store chosen by the current rules (dry run by default)."""
    admin = _storage_admin(config_path, storage_dir, store_url, files_dir)
    try:
        moves = admin._router().migrate(account and account.lower(), dry_run=not apply_moves)
    except Exception as error:
        raise click.ClickException(str(error)) from error
    for move in moves:
        click.echo(f"{move['status']:<8} {move['account']}/{move['name']}  {move['from']} -> {move['to']}  "
                   f"{move['bytes']} B" + (f"  {move['error']}" if "error" in move else ""))
    total = sum(move["bytes"] for move in moves)
    click.echo(f"{len(moves)} file(s), {total} bytes" + ("" if apply_moves else " (dry run: add --apply)"), err=True)
    sys.exit(1 if any(move["status"] == "failed" for move in moves) else 0)


@service_storage.command("paths")
@_with_options(_storage_options)
@click.option("--state-dir", type=click.Path(file_okay=False), default=None, help="Keys, secret, audit, identities")
@click.option("--keys-file", "keys_file_path", type=click.Path(dir_okay=False), default=None)
@click.option("--audit-file", type=click.Path(dir_okay=False), default=None)
@click.option("--identities-file", type=click.Path(dir_okay=False), default=None)
@click.option("--temp-dir", type=click.Path(file_okay=False), default=None, help="Spool of large requests")
@click.option("--local-dir", "local_dir", type=click.Path(file_okay=False), default=None,
              help="Folder of the store 'local' (saved files_dir)")
@click.option("--jobs-dir", type=click.Path(file_okay=False), default=None,
              help="Spool and records of background uploads")
@click.option("--reset", "reset", multiple=True,
              type=click.Choice(["state_dir", "files_dir", "keys_file", "audit_file", "identities_file", "temp_dir",
                                 "jobs_dir"]),
              help="Forget a saved path (repeatable)")
def storage_paths(config_path, storage_dir, store_url, files_dir, state_dir, keys_file_path, audit_file,
                  identities_file, temp_dir, local_dir, jobs_dir, reset):
    """Save where the service keeps its databases (applied at the next start).

    Paths given by configuration or environment always win. Existing files
    are not moved: copy them first.
    """
    admin = _storage_admin(config_path, storage_dir, store_url, files_dir)
    changes = {name: os.path.abspath(value) for name, value in (
        ("state_dir", state_dir), ("keys_file", keys_file_path), ("audit_file", audit_file),
        ("identities_file", identities_file), ("temp_dir", temp_dir), ("files_dir", local_dir),
        ("jobs_dir", jobs_dir))
        if value is not None}
    changes.update(dict.fromkeys(reset))
    if changes:
        try:
            admin.update_paths(changes)
        except (ValueError, OSError) as error:
            raise click.ClickException(str(error)) from error
    for item in admin.storage_description()["paths"]:
        pending = item["saved"] and item["saved"] != item["value"]
        note = " (set by configuration)" if item["locked"] else (
            f" -> {item['saved']} at next start" if pending else "")
        click.echo(f"{item['name']:<16} {item['value'] or '-'}{note}")


@cli.group()
@_with_options(shortcuts.connection_options)
@click.pass_context
def remote(context, url, api_key, ca_file):
    """Use a remote ARCHON service (compression and verification happen locally).

    The service comes from the options, else the profile (see 'archon
    profile list'); 'archon store/restore/list/delete/link' are shorter equivalents.
    """
    context.obj = _client(context, url, api_key, ca_file)


def _client(context, url, api_key, ca_file):
    return shortcuts.Remote(shortcuts.endpoint(context, url, api_key, ca_file)).client


def _remote_call(function, *args, **kwargs):
    from ..client import ArchonHTTPError

    try:
        return function(*args, **kwargs)
    except (ArchonHTTPError, OSError, ValueError) as error:
        raise click.ClickException(str(error)) from error


@remote.command("upload")
@click.argument("file_path", type=click.Path(exists=True, dir_okay=False))
@click.option("--name", default=None, help="Stored name (default: file name)")
@click.option("-m", "--mode", type=click.Choice(["fast", "balanced", "ultra", "boost"]), default=None)
@click.option("--server-side", is_flag=True, help="Send raw bytes and let the server compress")
@click.option("--codec", type=click.Choice(["auto", "zstd", "zlib", "lzma"]), default=None,
              help="Block codec (default auto: lzma in boost mode, else zstd when available)")
@click.option("--workers", type=click.IntRange(1, 32), default=None,
              help=_WORKERS_HELP.format(what="local block encoders"))
@click.pass_obj
def remote_upload(client, file_path, name, mode, server_side, codec, workers):
    """Store FILE_PATH (an .archon file is verified and stored as is)."""
    click.echo(json.dumps(_remote_call(client.upload, file_path, name, mode=mode, local=not server_side,
                                       codec=codec, workers=_workers(workers))))


@remote.command("download")
@click.argument("name")
@click.option("-o", "--output", "output_path", default=None, help="Destination (default: NAME)")
@click.option("--server-side", is_flag=True, help="Let the server decompress (default: verify locally)")
@click.option("--workers", type=click.IntRange(1, 32), default=None,
              help=_WORKERS_HELP.format(what="local block verifiers/decoders"))
@click.pass_obj
def remote_download(client, name, output_path, server_side, workers):
    """Restore a stored file atomically."""
    size = _remote_call(client.download, name, output_path or name, local=not server_side,
                        workers=_workers(workers))
    click.echo(f"{output_path or name}: {size} bytes", err=True)


@remote.command("list")
@click.pass_obj
def remote_list(client):
    """List stored files as JSON."""
    click.echo(json.dumps(_remote_call(client.files), indent=2, ensure_ascii=False))


@remote.command("delete")
@click.argument("name")
@click.pass_obj
def remote_delete(client, name):
    """Delete a stored file."""
    _remote_call(client.delete, name)


@remote.command("link")
@click.argument("name")
@click.option("--ttl", type=click.IntRange(1, 7 * 24 * 3600), default=3600, show_default=True)
@click.pass_obj
def remote_link(client, name, ttl):
    """Print an expiring link readable without credentials."""
    link = _remote_call(client.link, name, ttl)
    click.echo(link.get("url") or link["path"])



@cli.group()
@_with_options(shortcuts.connection_options)
@click.pass_context
def live(context, url, api_key, ca_file):
    """Live streaming: publish a stream, watch it as it is produced.

    Blocks are compressed as data arrives and verified by every viewer;
    viewers can join at any time and resume after a disconnection.
    """
    context.obj = _client(context, url, api_key, ca_file)


@live.command("publish")
@click.argument("name")
@click.argument("source", default=STDIO)
@click.option("--type", "media_type", default=None,
              help='Media type (default from NAME), e.g. video/webm;codecs="vp8,opus"')
@click.option("--segment", type=click.Choice(["bytes", "webm", "mp4"]), default=None,
              help="Key points for late viewers (default from the media type)")
@click.option("--latency-ms", type=click.IntRange(0, 60000), default=100, show_default=True,
              help="Maximum delay before a pending byte is sent in a block")
@click.option("--block-size", type=click.IntRange(4096, 8 * 1024 * 1024), default=None,
              help="Maximum block size (default 256 KiB)")
@click.option("-m", "--mode", type=click.Choice(["fast", "balanced", "ultra", "streaming"]),
              default="fast", show_default=True)
@click.option("--record", is_flag=True, help="Also store the stream on the server as NAME")
@click.option("--record-as", default=None, help="Also store the stream under this file name")
@click.option("--public", is_flag=True, help="Anyone knowing the account and NAME can watch")
@click.option("--server-side", is_flag=True, help="Send raw bytes; the server cuts and compresses")
@click.option("--codec", type=click.Choice(["auto", "zstd", "zlib"]), default=None,
              help="Block codec (default auto: zstd when available)")
@click.pass_obj
def live_publish(client, name, source, media_type, segment, latency_ms, block_size, mode, record,
                 record_as, public, server_side, codec):
    """Publish SOURCE (file, or - for stdin) live as NAME until it ends.

    \b
    ffmpeg -i input -c:v libvpx -c:a libopus -f webm - | archon live publish cam.webm
    """
    stream = click.get_binary_stream("stdin") if source == STDIO else source
    click.echo(f"Publishing '{name}' (watch: archon live watch {name})", err=True)
    summary = _remote_call(client.publish, name, stream, media_type=media_type, segment=segment,
                           latency=latency_ms / 1000, mode=mode, block_size=block_size,
                           record=record_as or record or None, public=public, local=not server_side,
                           codec=codec)
    click.echo(json.dumps(summary, ensure_ascii=False))


@live.command("watch")
@click.argument("name")
@click.option("-o", "--output", "output_path", default=STDIO, help="Destination file (default: stdout)")
@click.option("--from", "start", default="live", show_default=True,
              help="live, start (oldest kept), now (next key point) or a block id")
@click.option("--account", default=None, help="Owner of a public channel")
@click.option("--link", default=None, help="Signed link from 'archon live link'")
@click.option("--no-reconnect", is_flag=True, help="Stop at the first disconnection")
@click.option("--stats", is_flag=True, help="Print block id, size and latency to stderr")
@click.pass_obj
def live_watch(client, name, output_path, start, account, link, no_reconnect, stats):
    """Write the live stream NAME to a file or stdout as it arrives."""
    if start not in ("live", "start", "now"):
        if not start.isdigit():
            raise click.BadParameter("must be live, start, now or a block id", param_hint="--from")
        start = int(start)

    def on_block(info, data):
        metadata = info.metadata or {}
        sent = metadata.get("time")
        latency = f"{time.time() * 1000 - sent:.0f} ms" if isinstance(sent, int) else "?"
        kind = next((flag for flag in ("init", "key", "heartbeat") if metadata.get(flag)), "")
        if "end" in metadata:
            kind = f"end:{metadata['end']}"
        click.echo(f"block {info.block_id} {len(data)} B {kind} latency {latency}", err=True)

    try:
        output = _binary_stdout() if output_path == STDIO else open(output_path, "wb")
    except (OSError, ValueError) as error:
        raise click.ClickException(str(error)) from error
    total = 0
    try:
        for data in client.watch(name, start=start, account=account, link=link,
                                 reconnect=not no_reconnect, on_block=on_block if stats else None):
            output.write(data)
            output.flush()
            total += len(data)
    except BrokenPipeError as error:
        _silence_closed_stdout(error)
    except Exception as error:
        raise click.ClickException(str(error)) from error
    finally:
        if output_path != STDIO:
            output.close()
    click.echo(f"'{name}' ended: {total} bytes received", err=True)


@live.command("list")
@click.pass_obj
def live_list(client):
    """List your live channels as JSON."""
    click.echo(json.dumps(_remote_call(client.live_channels), indent=2, ensure_ascii=False))


@live.command("info")
@click.argument("name")
@click.option("--account", default=None, help="Owner of a public channel")
@click.pass_obj
def live_info(client, name, account):
    """Describe a live channel (viewers, rates, ratio, backlog) as JSON."""
    click.echo(json.dumps(_remote_call(client.live_info, name, account=account), indent=2,
                          ensure_ascii=False))


@live.command("stop")
@click.argument("name")
@click.pass_obj
def live_stop(client, name):
    """End a live channel (its publisher is disconnected)."""
    _remote_call(client.live_stop, name)


@live.command("link")
@click.argument("name")
@click.option("--ttl", type=click.IntRange(1, 7 * 24 * 3600), default=3600, show_default=True)
@click.option("--player", is_flag=True, help="Print the web player URL instead of the stream URL")
@click.pass_obj
def live_link(client, name, ttl, player):
    """Print an expiring link to watch NAME without credentials."""
    link = _remote_call(client.live_link, name, ttl)
    key = "player" if player else ""
    click.echo(link.get(f"{key}_url" if key else "url") or link[f"{key}_path" if key else "path"])


if __name__ == "__main__":
    cli()
