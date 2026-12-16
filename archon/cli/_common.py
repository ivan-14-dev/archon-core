"""Helpers shared by the CLI modules."""

import os
import sys

import click

from .. import __version__, editions

STDIO = "-"
# Default worker threads when neither --workers nor ARCHON_MAX_THREADS is set;
# the engine further caps them by max_memory_mb and the block size.
AUTO_WORKERS = max(1, min(os.cpu_count() or 1, 8))
WORKERS_HELP = ("Parallel {what}; output order is unchanged "
                "(default: min(CPUs, 8), or ARCHON_MAX_THREADS)")
MODES = ["fast", "balanced", "ultra", "boost"]
CODECS = ["auto", "zstd", "zlib", "lzma"]


def workers(value):
    if value is not None:
        return value
    try:
        return max(1, min(int(os.environ["ARCHON_MAX_THREADS"]), 32))
    except (KeyError, ValueError):
        return AUTO_WORKERS


def binary_stdout():
    output = click.get_binary_stream("stdout")
    if output.isatty():
        raise ValueError("refusing to write binary data to a terminal; use -o FILE or a pipe")
    return output


def silence_closed_stdout(error):
    """After the reader of a stdout pipe exits, avoid a second error at exit."""
    if isinstance(error, BrokenPipeError):
        try:
            devnull = os.open(os.devnull, os.O_WRONLY)
            os.dup2(devnull, sys.stdout.fileno())
            os.close(devnull)
        except (AttributeError, OSError, ValueError):
            pass


def progress_enabled(progress):
    return click.get_text_stream("stderr").isatty() if progress is None else progress


def version_message():
    installed = editions.edition()
    return f"ARCHON {__version__} ({installed.name} edition, {installed.distribution})"
