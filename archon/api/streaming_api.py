"""Local and HTTP streaming with decompressed, half-open byte ranges.

The HTTP server exposes ``/media``: the decompressed file with HTTP Range
(206/416), HEAD, strong ETags and conditional requests, so browsers can play and
seek inside compressed audio/video. Its first request fully verifies the archive
to build an in-memory index; every later response verifies only the blocks it
serves (selected-block verification, see format.range_index).
"""

import base64
import hashlib
import html
import http.server
import ipaddress
import socketserver
import json
import mimetypes
import re
import sys
import threading
from pathlib import Path
from typing import Iterator, Optional
from urllib.parse import parse_qs, quote, urlparse

from ..streaming.decoder_stream import ArchonStreamDecoder
from ..streaming.stream_io import ArchonStreamIO, validate_block_size


def _validate_range(start, end, block_size):
    validate_block_size(block_size)
    start = 0 if start is None else start
    if type(start) is not int or start < 0:
        raise ValueError("start must be a nonnegative integer")
    if end is not None and (type(end) is not int or end < start):
        raise ValueError("end must be an integer greater than or equal to start")
    return start


MEDIA_CHUNK_SIZE = 64 * 1024
_DIGITS = re.compile(r"[0-9]+")


class RangeNotSatisfiable(ValueError):
    pass


def parse_byte_range(header, size):
    """Return a half-open (start, end) for a single byte range, or None.

    None means "serve the full representation": no header, another unit,
    several ranges or a syntactically invalid range (RFC 9110 lets servers
    ignore Range). Raises RangeNotSatisfiable for a valid range outside size.
    """
    if header is None:
        return None
    unit, separator, spec = header.partition("=")
    if unit.strip().lower() != "bytes" or not separator or "," in spec:
        return None
    first, dash, last = (part.strip() for part in spec.strip().partition("-"))
    if not dash or (first and not _DIGITS.fullmatch(first)) or (last and not _DIGITS.fullmatch(last)):
        return None
    if not first:
        if not last:
            return None
        suffix = int(last)
        if suffix == 0 or size == 0:
            raise RangeNotSatisfiable(header)
        return max(0, size - suffix), size
    start = int(first)
    if last and int(last) < start:
        return None
    if start >= size:
        raise RangeNotSatisfiable(header)
    return start, size if not last else min(size, int(last) + 1)


def _entity_tags(header):
    return [tag.strip() for tag in header.split(",") if tag.strip()]


def _weak_match(header, etag):
    tags = _entity_tags(header)
    return "*" in tags or any(tag.removeprefix("W/") == etag for tag in tags)


def media_type_for(file_path):
    """Guess the media type of the original file from 'name.ext.archon'."""
    name = Path(file_path).name
    if name.endswith(".archon"):
        name = name[:-len(".archon")]
    media_type, encoding = mimetypes.guess_type(name, strict=False)
    return "application/octet-stream" if media_type is None or encoding else media_type


class _MediaIndex:
    """Lazily built, shared RangeIndex; rebuilt when the archive is replaced."""

    def __init__(self, file_path, index_path=None, limits=None):
        self.file_path = file_path
        self.index_path = index_path
        self.limits = limits
        self.lock = threading.Lock()
        self.index = None

    def get(self, stale=None):
        from ..format.range_index import build_memory_index, load_index

        with self.lock:
            if self.index is None or self.index is stale:
                self.index = (
                    build_memory_index(self.file_path, self.limits) if self.index_path is None
                    else load_index(self.index_path, self.limits)
                )
            return self.index


def plan_media(index, header):
    """Return (status, start, end, extra headers) for a media request.

    ``header(name)`` returns a request header or None. Implements strong ETag
    preconditions (If-Match, If-None-Match, If-Range) and single byte ranges.
    """
    size = index.original_size
    etag = f'"{index.etag}"'
    if_match = header("If-Match")
    if if_match is not None and "*" not in _entity_tags(if_match) \
            and etag not in _entity_tags(if_match):
        return 412, 0, 0, {}
    if_none_match = header("If-None-Match")
    if if_none_match is not None and _weak_match(if_none_match, etag):
        return 304, 0, 0, {}
    requested = header("Range")
    if_range = header("If-Range")
    # Only a strong ETag validates If-Range; dates and stale tags get 200.
    if requested is not None and if_range is not None and if_range.strip() != etag:
        requested = None
    try:
        selected = parse_byte_range(requested, size)
    except RangeNotSatisfiable:
        return 416, 0, 0, {"Content-Range": f"bytes */{size}"}
    if selected is None:
        return 200, 0, size, {}
    start, end = selected
    return 206, start, end, {"Content-Range": f"bytes {start}-{end - 1}/{size}"}


def open_media(media_index, header, *, head=False):
    """Plan a request and open its byte stream before any status is sent.

    Returns (index, status, start, end, extra, first, chunks); ``chunks`` must
    be closed. The first block is decoded and the index binding checked here,
    so failures surface as errors; a replaced archive is re-indexed once.
    """
    from ..format.range_index import stream_range

    index = None
    for attempt in range(2):
        index = media_index.get(stale=index)
        status, start, end, extra = plan_media(index, header)
        stop = end if status in (200, 206) and not head else start
        chunks = stream_range(media_index.file_path, index, start, stop,
                              MEDIA_CHUNK_SIZE, media_index.limits)
        try:
            first = next(chunks, None)
        except ValueError as error:
            chunks.close()
            if attempt or not str(error).startswith("Stale range index"):
                raise
            continue
        return index, status, start, end, extra, first, chunks


_PAGE_STYLE = (
    "body{margin:0;background:#0f0f0f;color:#f1f1f1;font:15px system-ui,sans-serif}"
    "main{max-width:1100px;margin:auto;padding:24px}"
    "video,audio,img{width:100%;max-height:75vh;background:#000;border-radius:12px}"
    "h1{font-size:20px;word-break:break-all}a{color:#3ea6ff}p{color:#aaa}"
)
_PAGE_CSP = (
    "default-src 'none'; media-src 'self'; img-src 'self'; "
    f"style-src 'sha256-{base64.b64encode(hashlib.sha256(_PAGE_STYLE.encode()).digest()).decode()}'; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
)


def player_page(file_path, media_type):
    name = Path(file_path).name
    if name.endswith(".archon"):
        name = name[:-len(".archon")]
    title = html.escape(name)
    kind = media_type.split("/", 1)[0]
    if kind in ("video", "audio"):
        player = f'<{kind} controls autoplay preload="metadata" src="/media"></{kind}>'
    elif kind == "image":
        player = f'<img alt="{title}" src="/media">'
    else:
        player = "<p>No inline preview for this type.</p>"
    return (
        '<!doctype html><html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{title} - ARCHON</title><style>{_PAGE_STYLE}</style></head><body><main>"
        f"{player}<h1>{title}</h1><p>{html.escape(media_type)} &middot; decompressed on the fly"
        " with HTTP Range seeking; each served block is checksum-verified.</p>"
        '<p><a href="/media?download=1">Download</a> &middot; <a href="/info">Archive info</a></p>'
        "</main></body></html>"
    ).encode("utf-8")


def _loopback(host):
    """True for names and addresses that stay on this machine."""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


class _LocalHTTPServer(http.server.ThreadingHTTPServer):
    """ThreadingHTTPServer without the reverse DNS lookup of server_bind().

    HTTPServer.server_bind() calls socket.getfqdn(), which can block for
    seconds on some machines (macOS with a slow resolver); the name is unused.
    """

    def server_bind(self):
        # Plain HTTP by design: a local player, on loopback by default; a
        # warning is printed when it listens on a network address.
        socketserver.TCPServer.server_bind(self)  # NOSONAR
        host, port = self.server_address[:2]
        self.server_name, self.server_port = host, port


class ArchonStreamingAPI:
    def __init__(self, host: str = "localhost", port: int = 8080):
        self.host = host
        self.port = port
        self.stream_io = ArchonStreamIO()
        self.decoder = ArchonStreamDecoder()
        self.http_server = None
        self.server_thread = None

    def stream_file(self, file_path: str, start: Optional[int] = None,
                    end: Optional[int] = None, block_size: int = 4096, *,
                    verification: str = "full", index_path=None, limits=None) -> Iterator[bytes]:
        """Yield [start, end) in decompressed bytes, including end=0.

        Exhaustion validates every block and the footer, even outside the range.
        Consumers abandoning an iterator early cannot assume archive integrity.
        Opt-in ``verification='selected'`` requires an index_path and validates
        only selected blocks; unread corruption is not detected. Neither mode
        provides cryptographic authentication.
        """
        start = _validate_range(start, end, block_size)
        if verification not in ("full", "selected"):
            raise ValueError("verification must be 'full' or 'selected'")
        if verification == "selected":
            from ..format.range_index import stream_range
            yield from stream_range(file_path, index_path, start, end, block_size, limits)
            return
        decoder = ArchonStreamDecoder(limits=limits)
        for block in decoder.decode_stream(file_path, block_size):
            offset = block.metadata["offset"]
            data = block.decompressed_data
            first = max(start - offset, 0)
            last = len(data) if end is None else min(end - offset, len(data))
            for position in range(first, max(first, last), block_size):
                yield data[position:min(position + block_size, last)]

    def stream_file_range(self, file_path: str, start_byte: int, end_byte: int) -> Iterator[bytes]:
        return self.stream_file(file_path, start_byte, end_byte)

    def get_file_info(self, file_path: str) -> dict:
        return self.stream_io.get_file_info(file_path)

    def start_local_server(self, file_path: str, port: Optional[int] = None, *,
                           content_type: Optional[str] = None, index_path=None, limits=None):
        """Serve /, /media, /stream and /info until interrupted.

        ``index_path`` reuses a sidecar from ``archon index`` for /media instead of
        building one in memory; ``content_type`` overrides the guessed media type.
        """
        api = self
        server_port = self.port if port is None else port
        if type(server_port) is not int or not 0 <= server_port <= 65535:
            raise ValueError("port must be between 0 and 65535")
        if content_type is not None and (
            not isinstance(content_type, str) or not re.fullmatch(r"[\x21-\x7e][\x20-\x7e]*", content_type)
        ):
            raise ValueError("content_type must be printable ASCII")
        media_type = content_type or media_type_for(file_path)
        media_index = _MediaIndex(file_path, index_path, limits)
        filename = Path(file_path).name
        if filename.endswith(".archon"):
            filename = filename[:-len(".archon")]
        quoted_name = quote(filename or "download", safe="")

        class StreamingHTTPHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_HEAD(self):
                url = urlparse(self.path)
                if url.path == "/media":
                    self._handle_media(parse_qs(url.query), head=True)
                elif url.path == "/":
                    self._send_page(head=True)
                elif url.path in ("/stream", "/info"):
                    self._send_json(405, {"error": "Method not allowed", "code": 405},
                                    head=True, headers={"Allow": "GET"})
                else:
                    self._send_error(404, "Endpoint not found", head=True)

            def do_GET(self):
                url = urlparse(self.path)
                if url.path == "/media":
                    self._handle_media(parse_qs(url.query))
                elif url.path == "/":
                    self._send_page()
                elif url.path == "/stream":
                    self._handle_stream_request(parse_qs(url.query, keep_blank_values=True))
                elif url.path == "/info":
                    try:
                        self._send_json(200, api.get_file_info(file_path))
                    except FileNotFoundError:
                        self._send_error(404, "File not found")
                    except Exception as error:
                        self._send_error(500, str(error))
                else:
                    self._send_error(404, "Endpoint not found")

            def _handle_stream_request(self, query):
                try:
                    start = int(query.get("start", ["0"])[0])
                    end = int(query["end"][0]) if "end" in query else None
                    block_size = int(query.get("block_size", ["4096"])[0])
                    _validate_range(start, end, block_size)
                except (ValueError, TypeError) as error:
                    self._send_error(400, str(error))
                    return
                chunks = api.stream_file(file_path, start, end, block_size)
                started = False
                try:
                    # Open and validate the first block before committing to 200.
                    first = next(chunks, None)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    started = True
                    if first is not None:
                        self._write_chunk(first)
                    for chunk in chunks:
                        self._write_chunk(chunk)
                    self.wfile.write(b"0\r\n\r\n")
                    self.wfile.flush()
                except Exception as error:
                    if started:
                        # No terminal chunk: clients detect a truncated response.
                        self.close_connection = True
                        self.log_error("ARCHON stream failed: %s", error)
                    else:
                        self._send_error(404 if isinstance(error, FileNotFoundError) else 500, str(error))
                finally:
                    chunks.close()

            def _send_page(self, head=False):
                body = player_page(file_path, media_type)
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Content-Security-Policy", _PAGE_CSP)
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Referrer-Policy", "no-referrer")
                self.end_headers()
                if not head:
                    self.wfile.write(body)

            def _handle_media(self, query, head=False):
                try:
                    index, status, start, end, extra, first, chunks = open_media(
                        media_index, self.headers.get, head=head)
                except Exception as error:
                    self._send_error(404 if isinstance(error, FileNotFoundError) else 500,
                                     str(error), head=head)
                    return
                try:
                    if status in (412, 416):
                        self._send_json(status, {"error": "Precondition failed" if status == 412
                                                 else "Range not satisfiable", "code": status},
                                        head=head, headers={"Accept-Ranges": "bytes", **extra})
                        return
                    self.send_response(status)
                    self.send_header("ETag", f'"{index.etag}"')
                    self.send_header("Accept-Ranges", "bytes")
                    self.send_header("Cache-Control", "no-cache")
                    if status == 304:
                        self.end_headers()
                        return
                    self.send_header("Content-Type", media_type)
                    self.send_header("Content-Length", str(end - start))
                    self.send_header("X-Content-Type-Options", "nosniff")
                    disposition = "attachment" if query.get("download") else "inline"
                    self.send_header("Content-Disposition", f"{disposition}; filename*=UTF-8''{quoted_name}")
                    for name, value in extra.items():
                        self.send_header(name, value)
                    self.end_headers()
                    if head:
                        return
                    if first is not None:
                        self.wfile.write(first)
                    for chunk in chunks:
                        self.wfile.write(chunk)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    # Players abort requests routinely when seeking.
                    self.close_connection = True
                except Exception as error:
                    # Headers are sent: a short body tells the client it failed.
                    self.close_connection = True
                    self.log_error("ARCHON media stream failed: %s", error)
                finally:
                    chunks.close()

            def _write_chunk(self, chunk):
                self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii"))
                self.wfile.write(chunk)
                self.wfile.write(b"\r\n")

            def _send_json(self, code, body, head=False, headers=None):
                data = json.dumps(body).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                for name, value in (headers or {}).items():
                    self.send_header(name, value)
                self.end_headers()
                if not head:
                    self.wfile.write(data)

            def _send_error(self, code, message, head=False):
                self._send_json(code, {"error": message, "code": code}, head=head)

        with _LocalHTTPServer((self.host, server_port), StreamingHTTPHandler) as server:
            self.http_server = server
            print(f"ARCHON streaming on {self.host}:{server.server_port}", file=sys.stderr)
            host = f"[{self.host}]" if ":" in self.host else self.host
            print(f"Player: http://{host}:{server.server_port}/ (seekable media: /media)",
                  file=sys.stderr)
            if not _loopback(self.host):
                print("Warning: plain HTTP on a network address; anyone on the network can read "
                      "the stream. For remote access, use the ARCHON service over HTTPS.", file=sys.stderr)
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                self.http_server = None

    def create_websocket_stream(self, file_path: str, websocket_url: str):
        raise NotImplementedError("WebSocket streaming is not implemented")

    def get_api_status(self) -> dict:
        return {
            "host": self.host,
            "port": self.port,
            "buffers_managed": 0,
            "decoder_stats": self.decoder.get_decoder_stats(),
            "stream_io_stats": self.stream_io.get_stream_stats(),
        }


def stream_file(file_path: str, start: Optional[int] = None,
                end: Optional[int] = None, block_size: int = 4096, *,
                verification: str = "full", index_path=None, limits=None) -> Iterator[bytes]:
    yield from ArchonStreamingAPI().stream_file(
        file_path, start, end, block_size,
        verification=verification, index_path=index_path, limits=limits,
    )


def start_local_server(file_path: str, port: int = 8080, host: str = "localhost", *,
                       content_type: Optional[str] = None, index_path=None, limits=None):
    ArchonStreamingAPI(host, port).start_local_server(
        file_path, content_type=content_type, index_path=index_path, limits=limits)
