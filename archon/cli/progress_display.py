"""ASCII terminal progress display for the CLI, written to stderr."""

import shutil

_UNITS = ("B", "KiB", "MiB", "GiB", "TiB", "PiB")
_SPINNER = "|/-\\"


def format_bytes(value):
    value = float(value)
    for unit in _UNITS:
        if value < 1024 or unit == _UNITS[-1]:
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024


def format_duration(seconds):
    if seconds is None:
        return "--:--"
    seconds = int(seconds + 0.5)
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"


class ProgressDisplay:
    """Progress callback rendering one self-overwriting status line.

    Redraws are throttled using the snapshot's own elapsed time; the speed is
    an exponential moving average so the ETA stays stable on bursty input.
    """

    BAR_WIDTH = 24
    SMOOTHING = 0.3

    def __init__(self, stream, interval=0.1, columns=None, counters=True):
        """``counters=False`` drops the output size and block count (transfers)."""
        self.stream = stream
        self.counters = counters
        self.interval = interval
        self.columns = columns
        self.last_draw = None
        self.last_sample = None
        self.rate = None
        self.drawn = 0
        self.spin = -1

    def __call__(self, progress):
        self._sample(progress)
        if not progress.done and self.last_draw is not None \
                and progress.elapsed - self.last_draw < self.interval:
            return
        self.last_draw = progress.elapsed
        columns = None if progress.done else (
            self.columns or shutil.get_terminal_size((80, 24)).columns)
        self._draw(self.render(progress, columns), final=progress.done)

    def _sample(self, progress):
        if self.last_sample is not None:
            elapsed, consumed = self.last_sample
            delta = progress.elapsed - elapsed
            if delta > 0:
                instant = (progress.input_bytes - consumed) / delta
                self.rate = instant if self.rate is None else (
                    self.SMOOTHING * instant + (1 - self.SMOOTHING) * self.rate)
        self.last_sample = (progress.elapsed, progress.input_bytes)

    def eta(self, progress):
        if progress.done:
            return 0.0
        if progress.total_input_bytes is None or not self.rate:
            return progress.eta
        return max(0, progress.total_input_bytes - progress.input_bytes) / self.rate

    def render(self, progress, columns=None):
        """Return one line; live lines fit ``columns`` by shrinking the bar and
        dropping the least important fields first."""
        operation = progress.operation
        # Speed is always measured on original (uncompressed) data.
        speed = progress.input_rate if operation == "compress" else progress.output_rate
        if progress.done:
            original, encoded = (progress.input_bytes, progress.output_bytes) \
                if operation == "compress" else (progress.output_bytes, progress.input_bytes)
            ratio = f" ({encoded / original:.1%})" if original else ""
            return (f"{operation} 100.0% [{'#' * self.BAR_WIDTH}] {format_bytes(progress.input_bytes)}"
                    f" -> {format_bytes(progress.output_bytes)}{ratio} in"
                    f" {format_duration(progress.elapsed)}, {format_bytes(speed)}/s avg,"
                    f" {progress.blocks} blocks")
        fraction = progress.fraction
        fields = [f"{format_bytes(speed)}/s"]
        if fraction is None:
            self.spin = (self.spin + 1) % len(_SPINNER)
            head = f"{operation} {_SPINNER[self.spin]} {format_bytes(progress.input_bytes)} read"
            fields.append(f"{format_duration(progress.elapsed)} elapsed")
            bar = None
        else:
            head = f"{operation} {fraction:6.1%}"
            fields.insert(0, f"{format_bytes(progress.input_bytes)}/{format_bytes(progress.total_input_bytes)}")
            fields.append(f"ETA {format_duration(self.eta(progress))}")
            bar = fraction
        if self.counters:
            fields += [f"out {format_bytes(progress.output_bytes)}", f"{progress.blocks} blk"]
        limit = None if columns is None else max(1, columns - 1)
        while True:
            tail = "  ".join(fields)
            if bar is None:
                line = f"{head}  {tail}"
                if limit is None or len(line) <= limit or len(fields) == 1:
                    return line if limit is None else line[:limit]
            else:
                room = self.BAR_WIDTH if limit is None else limit - len(head) - len(tail) - 4
                if room >= 10 or len(fields) == 1:
                    width = max(0, min(self.BAR_WIDTH, room))
                    filled = int(bar * width)
                    line = f"{head} [{'#' * filled}{'-' * (width - filled)}] {tail}" if width \
                        else f"{head} {tail}"
                    return line if limit is None else line[:limit]
            fields.pop()

    def _draw(self, line, final=False):
        self.stream.write("\r" + line + " " * max(0, self.drawn - len(line))
                          + ("\n" if final else ""))
        self.stream.flush()
        self.drawn = 0 if final else len(line)

    def finish(self):
        """Terminate a partially drawn line, e.g. after a failure."""
        if self.drawn:
            self.stream.write("\n")
            self.stream.flush()
            self.drawn = 0
