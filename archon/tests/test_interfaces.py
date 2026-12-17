"""Regression tests for CLI, streaming, and HTTP container consumers."""

import http.client
import inspect
import io
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from click.testing import CliRunner

from archon.api.streaming_api import ArchonStreamingAPI, stream_file
from archon.cli.archon_cli import ArchonCLI, cli
from archon.core.archon_core import ArchonEngine
from archon.format.container import ArchonContainer
from archon.streaming.decoder_stream import ArchonStreamDecoder
from archon.streaming.stream_io import ArchonStreamIO, MAX_STREAM_BLOCK_SIZE


class TestInterfaces(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(dir=".", prefix=".archon-test-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        self.data = bytes(range(256)) * 20 + b"tail"
        self.source = self.root / "source"
        self.source.write_bytes(self.data)
        self.archive = self.root / "source.archon"
        options = {"mix_stderr": False} if "mix_stderr" in inspect.signature(CliRunner).parameters else {}
        self.runner = CliRunner(**options)
        self.engine = ArchonEngine()

    def make_archive(self, data=None, block_size=257):
        with self.archive.open("wb") as output:
            self.engine.compress_stream(
                io.BytesIO(self.data if data is None else data), output,
                block_size=block_size,
            )
        return self.archive

    def test_cli_round_trip_reopens_archive(self):
        result = self.runner.invoke(cli, ["compress", str(self.source), "-o", str(self.archive)])
        self.assertEqual(result.exit_code, 0, result.output)
        restored = self.root / "restored"
        result = self.runner.invoke(cli, ["decompress", str(self.archive), "-o", str(restored)])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(restored.read_bytes(), self.data)
        result = self.runner.invoke(cli, ["inspect", str(self.archive)])
        self.assertEqual(result.exit_code, 0, result.output)
        result = self.runner.invoke(cli, ["compress", str(self.source), "-o", str(self.archive),
                                          "--codec", "zlib", "--workers", "2"])
        self.assertEqual(result.exit_code, 0, result.output)
        archive = self.archive.read_bytes()
        self.assertEqual({info.codec for info in ArchonContainer.deserialize(archive).blocks}, {"zlib"})
        self.assertEqual(self.engine.decompress(archive), self.data)
        result = self.runner.invoke(cli, ["compress", str(self.source), "-o", str(self.archive),
                                          "--mode", "boost"])
        self.assertEqual(result.exit_code, 0, result.output)
        archive = self.archive.read_bytes()
        self.assertEqual({info.codec for info in ArchonContainer.deserialize(archive).blocks} - {"raw"},
                         {"lzma"})
        self.assertEqual(self.engine.decompress(archive), self.data)
        result = self.runner.invoke(cli, ["compress", str(self.source), "--codec", "brotli"])
        self.assertNotEqual(result.exit_code, 0)

    def test_cli_import_and_codec_stay_light(self):
        # Interpreter startup dominates small CLI runs: servers, TLS and tar
        # load only in the commands using them, and worker pools never pull
        # in concurrent.futures (and its logging import).
        code = ("import sys, archon, archon.cli.archon_cli\n"
                "data = bytes(range(256)) * 12000\n"
                "for workers in (1, 4):\n"
                "    assert archon.decompress(archon.compress(data, workers=workers), workers=workers) == data\n"
                "    encoder = archon.Compressor(workers=workers)\n"
                "    archive = encoder.compress(data) + encoder.flush()\n"
                "    assert archon.Decompressor(workers=workers).decompress(archive) == data\n"
                "print(sorted(name for name in ('http.server', 'http.client', 'ssl', 'tarfile', 'tempfile',"
                " 'concurrent.futures', 'logging') if name in sys.modules))\n")
        root = str(Path(__file__).resolve().parents[2])
        result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                                env=dict(os.environ, PYTHONPATH=root))
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "[]"), result.stderr)

    def test_cli_stdin_stdout_round_trips_keep_stdout_clean(self):
        result = self.runner.invoke(cli, ["compress", "-"], input=self.data)
        self.assertEqual(result.exit_code, 0, result.stderr)
        archive = result.stdout_bytes
        self.assertTrue(archive.startswith(ArchonContainer.MAGIC))
        self.assertIn("Compressed", result.stderr)
        result = self.runner.invoke(cli, ["decompress", "-", "--workers", "3"], input=archive)
        self.assertEqual(result.exit_code, 0, result.stderr)
        self.assertEqual(result.stdout_bytes, self.data)
        result = self.runner.invoke(cli, ["compress", str(self.source), "-o", "-"])
        self.assertEqual(result.stdout_bytes, archive)
        self.archive.write_bytes(archive)
        result = self.runner.invoke(cli, ["decompress", str(self.archive), "-o", "-"])
        self.assertEqual(result.stdout_bytes, self.data)
        restored = self.root / "restored"
        result = self.runner.invoke(cli, ["decompress", "-", "-o", str(restored)], input=archive)
        self.assertEqual(result.exit_code, 0, result.stderr)
        self.assertEqual(restored.read_bytes(), self.data)
        result = self.runner.invoke(cli, ["decompress", "-"], input=archive[:-1])
        self.assertEqual(result.exit_code, 1)
        self.assertIn("Decompression failed", result.stderr)
        result = self.runner.invoke(cli, ["compress", str(self.source), "-b", "-o", "-"])
        self.assertEqual((result.exit_code, result.stdout_bytes), (1, b""))

    def test_cli_progress_is_opt_in_on_stderr(self):
        result = self.runner.invoke(cli, ["compress", str(self.source), "-o", str(self.archive)])
        self.assertNotIn("100.0%", result.stderr)
        for command in (["compress", str(self.source), "-o", str(self.archive)],
                        ["decompress", str(self.archive), "-o", "-"]):
            result = self.runner.invoke(cli, command + ["--progress"])
            self.assertEqual(result.exit_code, 0, result.stderr)
            self.assertIn(f"{command[0]} 100.0%", result.stderr)
        self.assertEqual(result.stdout_bytes, self.data)

    def test_empty_cli_and_benchmark(self):
        self.source.write_bytes(b"")
        for command in ("compress", "benchmark"):
            result = self.runner.invoke(cli, [command, str(self.source)])
            self.assertEqual(result.exit_code, 0, result.output)
        result = self.runner.invoke(cli, ["decompress", str(self.archive), "-o", str(self.root / "empty")])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual((self.root / "empty").read_bytes(), b"")
        self.assertEqual(b"".join(stream_file(self.archive)), b"")

    def test_benchmark_verifies_round_trip(self):
        result = self.runner.invoke(cli, ["benchmark", str(self.source)])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("round-trip verified", result.output)
        with patch.object(ArchonEngine, "decompress_stream", return_value={}):
            result = self.runner.invoke(cli, ["benchmark", str(self.source)])
        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("round-trip verification failed", result.output)

    def test_benchmark_directory_propagates_failure(self):
        with patch.object(ArchonEngine, "compress_stream", side_effect=OSError("failure")):
            result = self.runner.invoke(cli, ["benchmark", str(self.root)])
        self.assertNotEqual(result.exit_code, 0)

    def test_directory_round_trip_is_tar_not_automatic_extraction(self):
        directory = self.root / "directory"
        directory.mkdir()
        (directory / "empty-dir").mkdir()
        (directory / "file").write_bytes(self.data)
        result = self.runner.invoke(cli, ["compress", str(directory)])
        self.assertEqual(result.exit_code, 0, result.output)
        archive = Path(str(directory) + ".tar.archon")
        result = self.runner.invoke(cli, ["decompress", str(archive)])
        self.assertEqual(result.exit_code, 0, result.output)
        with tarfile.open(str(directory) + ".tar") as restored:
            self.assertEqual(restored.extractfile("directory/file").read(), self.data)
            self.assertTrue(restored.getmember("directory/empty-dir").isdir())

    def test_directory_failure_preserves_output_and_cleans_temporary_tar(self):
        self.archive.write_bytes(b"keep")
        before = set(self.root.iterdir())
        with patch("tempfile.tempdir", str(self.root)), \
                patch.object(ArchonEngine, "compress", side_effect=OSError("failure")):
            result = self.runner.invoke(cli, ["compress", str(self.root), "-o", str(self.archive)])
        self.assertNotEqual(result.exit_code, 0)
        self.assertEqual(self.archive.read_bytes(), b"keep")
        self.assertEqual(set(self.root.iterdir()), before)

    def test_directory_excludes_temporary_tree_and_output(self):
        self.archive.write_bytes(b"existing output")
        with patch("tempfile.tempdir", str(self.root)):
            result = self.runner.invoke(cli, ["compress", str(self.root), "-o", str(self.archive)])
        self.assertEqual(result.exit_code, 0, result.output)
        with tarfile.open(fileobj=io.BytesIO(self.engine.decompress(self.archive))) as restored:
            names = restored.getnames()
            self.assertNotIn(f"{self.root.name}/{self.archive.name}", names)
            self.assertFalse(any("/.archon-" in name for name in names))
            self.assertEqual(restored.extractfile(f"{self.root.name}/source").read(), self.data)
        self.assertFalse(list(self.root.glob(".archon-*")))

    def test_benchmark_uses_default_temporary_location(self):
        original_temporary_file = tempfile.TemporaryFile
        with patch("tempfile.tempdir", str(self.root)), \
                patch("tempfile.TemporaryFile", wraps=original_temporary_file) as temporary:
            result = self.runner.invoke(cli, ["benchmark", str(self.source)])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(temporary.call_count, 2)
        self.assertTrue(all(call.args == () and call.kwargs == {} for call in temporary.call_args_list))

    def test_corrupt_archive_preserves_destination(self):
        self.make_archive()
        self.archive.write_bytes(self.archive.read_bytes()[:-1])
        restored = self.root / "restored"
        restored.write_bytes(b"keep")
        result = self.runner.invoke(cli, ["decompress", str(self.archive), "-o", str(restored)])
        self.assertNotEqual(result.exit_code, 0)
        self.assertEqual(restored.read_bytes(), b"keep")

    def test_missing_input_preserves_destination(self):
        self.archive.write_bytes(b"keep")
        result = self.runner.invoke(cli, ["compress", str(self.root / "missing"), "-o", str(self.archive)])
        self.assertNotEqual(result.exit_code, 0)
        self.assertEqual(self.archive.read_bytes(), b"keep")

    def test_cli_stream_binary_stdout(self):
        self.make_archive()
        result = self.runner.invoke(cli, ["stream", str(self.archive), "--block-size", "37"])
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(result.stdout_bytes, self.data)
        self.assertEqual(result.stderr_bytes, b"")

    def test_cli_stream_errors_only_on_stderr(self):
        self.archive.write_bytes(b"invalid archive")
        result = self.runner.invoke(cli, ["stream", str(self.archive)])
        self.assertNotEqual(result.exit_code, 0)
        self.assertEqual(result.stdout_bytes, b"")
        self.assertTrue(result.stderr_bytes)

    def test_decompressed_ranges(self):
        self.make_archive()
        for start, end in ((0, None), (0, 0), (0, 1), (254, 521), (9, 9), (6000, None), (5100, 9999)):
            with self.subTest(start=start, end=end):
                chunks = list(stream_file(self.archive, start, end, 37))
                self.assertEqual(b"".join(chunks), self.data[start:end])
                self.assertTrue(all(0 < len(chunk) <= 37 for chunk in chunks))

    def test_invalid_range_arguments(self):
        self.make_archive()
        for start, end, size in (
            (-1, None, 10), (2, 1, 10), (0, -1, 10), (0, None, 0),
            (0, None, -1), (0, None, MAX_STREAM_BLOCK_SIZE + 1),
            (0, None, True), (True, None, 10), (0, 1.5, 10),
        ):
            with self.subTest(start=start, end=end, size=size):
                with self.assertRaises(ValueError):
                    list(stream_file(self.archive, start, end, size))

    def test_ranges_validate_footer_and_trailing_data(self):
        self.make_archive()
        valid = self.archive.read_bytes()
        for damaged in (valid[:-1], valid + b"trailing"):
            self.archive.write_bytes(damaged)
            for end in (None, 0, 1):
                with self.subTest(end=end, length=len(damaged)):
                    with self.assertRaises(ValueError):
                        list(stream_file(self.archive, 0, end))

    def test_actual_raw_and_zlib_blocks(self):
        import zlib
        with self.archive.open("wb") as output:
            ArchonContainer.write_stream(
                output,
                [(b"raw data", 8, "raw"), (zlib.compress(b"z" * 100), 100, "zlib")],
                {},
            )
        blocks = list(ArchonStreamIO(1).stream_read(self.archive))
        self.assertEqual([block.size for block in blocks], [8, 100])
        self.assertEqual([block.offset for block in blocks], [0, 8])
        self.assertEqual(b"".join(stream_file(self.archive, block_size=3)), b"raw data" + b"z" * 100)

    def test_range_validates_codec_outside_selected_bytes(self):
        with self.archive.open("wb") as output:
            ArchonContainer.write_stream(
                output, [(b"ok", 2, "raw"), (b"not zlib", 8, "zlib")], {},
            )
        with self.assertRaises(ValueError):
            list(stream_file(self.archive, 0, 1))

    def test_api_iterators_are_independent(self):
        self.make_archive()
        api = ArchonStreamingAPI()
        first = api.stream_file(self.archive, 0, 100, 10)
        second = api.stream_file(self.archive, 300, 400, 10)
        first_chunk = next(first)
        second_chunk = next(second)
        self.assertEqual(first_chunk + b"".join(first), self.data[:100])
        self.assertEqual(second_chunk + b"".join(second), self.data[300:400])

    def test_seek_decompressed_offset(self):
        self.make_archive()
        stream = ArchonStreamIO()
        stream.open_stream(self.archive)
        try:
            stream.seek(260)
            block = stream.read_next_block()
            self.assertEqual(block.offset, 257)
            self.assertEqual(ArchonStreamDecoder().decode_block(block).decompressed_data, self.data[260:514])
            selected = stream.stream_read_block(1)
            self.assertEqual(selected.offset, 257)
            self.assertEqual(stream.get_stream_stats()["cache_size"], 0)
        finally:
            stream.close_stream()

    def test_stream_writer_preserves_destination(self):
        self.archive.write_bytes(b"keep")

        def failing():
            yield b"partial"
            raise ValueError("broken")

        with self.assertRaises(ValueError):
            ArchonStreamIO().stream_write(failing(), self.archive)
        self.assertEqual(self.archive.read_bytes(), b"keep")
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["source", "source.archon"])

    def test_missing_stream_and_placeholder_raise(self):
        with self.assertRaises(FileNotFoundError):
            list(stream_file(self.archive))
        with self.assertRaises(NotImplementedError):
            ArchonStreamingAPI().create_websocket_stream("missing", "ws://localhost")

    def start_server(self):
        api = ArchonStreamingAPI(port=0)
        thread = threading.Thread(target=api.start_local_server, args=(self.archive,), daemon=True)
        thread.start()
        deadline = time.monotonic() + 5
        while api.http_server is None and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIsNotNone(api.http_server)
        server = api.http_server

        def cleanup():
            server.shutdown()
            thread.join(5)

        self.addCleanup(cleanup)
        connection = http.client.HTTPConnection("localhost", server.server_port, timeout=5)
        self.addCleanup(connection.close)
        self.assertIn(server.server_address[0], ("127.0.0.1", "::1"))
        return connection

    def test_network_addresses_are_not_loopback(self):
        from archon.api.streaming_api import _loopback
        for host in ("localhost", "127.0.0.1", "127.1.2.3", "::1", "[::1]"):
            self.assertTrue(_loopback(host), host)
        for host in ("0.0.0.0", "::", "192.168.1.5", "example.org"):
            self.assertFalse(_loopback(host), host)

    def test_server_start_does_not_resolve_its_name(self):
        # HTTPServer.server_bind() calls socket.getfqdn(), which can block for
        # seconds (macOS runners); the local server must not depend on it.
        self.make_archive()
        with patch("socket.getfqdn", side_effect=AssertionError("reverse DNS lookup")):
            connection = self.start_server()
        connection.request("GET", "/info")
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        response.read()

    def test_http_ranges_errors_and_framing(self):
        self.make_archive()
        connection = self.start_server()
        for url, code, expected in (
            ("/stream?start=254&end=521&block_size=7", 200, self.data[254:521]),
            ("/stream?end=0", 200, b""),
            ("/stream?start=-1", 400, None),
            ("/stream?end=bad", 400, None),
            ("/stream?block_size=0", 400, None),
            ("/missing", 404, None),
            ("/info", 200, None),
        ):
            connection.request("GET", url)
            response = connection.getresponse()
            self.assertEqual(response.status, code)
            self.assertEqual(response.version, 11)
            data = response.read()
            if expected is not None:
                self.assertEqual(data, expected)
                self.assertEqual(response.getheader("Transfer-Encoding"), "chunked")
            else:
                self.assertEqual(int(response.getheader("Content-Length")), len(data))

    def test_http_late_corruption_is_incomplete_response(self):
        self.make_archive()
        self.archive.write_bytes(self.archive.read_bytes()[:-1])
        connection = self.start_server()
        connection.request("GET", "/stream")
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        with self.assertRaises(http.client.IncompleteRead):
            response.read()

    def test_http_bad_header_fails_before_success(self):
        self.archive.write_bytes(b"invalid")
        connection = self.start_server()
        connection.request("GET", "/stream")
        response = connection.getresponse()
        self.assertEqual(response.status, 500)
        response.read()


    def media(self, connection, method="GET", headers=None, path="/media"):
        connection.request(method, path, headers=headers or {})
        response = connection.getresponse()
        return response, response.read()

    def test_http_media_ranges_and_conditional_requests(self):
        self.make_archive()
        connection = self.start_server()
        size = len(self.data)
        response, body = self.media(connection, "HEAD")
        self.assertEqual((response.status, body), (200, b""))
        self.assertEqual(int(response.getheader("Content-Length")), size)
        self.assertEqual(response.getheader("Accept-Ranges"), "bytes")
        etag = response.getheader("ETag")
        self.assertRegex(etag, r'^"[0-9a-f]{64}"$')
        for header, (start, end) in (("bytes=250-600", (250, 601)), ("bytes=-100", (size - 100, size)),
                                     ("bytes=5000-", (5000, size)), ("bytes=0-99999", (0, size))):
            response, body = self.media(connection, headers={"Range": header})
            self.assertEqual(response.status, 206, header)
            self.assertEqual(body, self.data[start:end])
            self.assertEqual(response.getheader("Content-Range"), f"bytes {start}-{end - 1}/{size}")
        for header in ("bytes=0-1,5-6", "items=0-1", "bytes=9-1", "bytes=x-"):
            response, body = self.media(connection, headers={"Range": header})
            self.assertEqual((response.status, body), (200, self.data), header)
        for header in (f"bytes={size}-", "bytes=-0"):
            response, body = self.media(connection, headers={"Range": header})
            self.assertEqual(response.status, 416)
            self.assertEqual(response.getheader("Content-Range"), f"bytes */{size}")
        for method in ("GET", "HEAD"):
            response, body = self.media(connection, method, {"If-None-Match": f"W/{etag}"})
            self.assertEqual((response.status, body), (304, b""))
        response, body = self.media(connection, headers={"Range": "bytes=0-9", "If-Range": etag})
        self.assertEqual((response.status, body), (206, self.data[:10]))
        response, body = self.media(connection, headers={"Range": "bytes=0-9", "If-Range": '"old"'})
        self.assertEqual((response.status, body), (200, self.data))
        response, body = self.media(connection, headers={"If-Match": '"old"'})
        self.assertEqual(response.status, 412)
        response, body = self.media(connection, "HEAD", path="/stream")
        self.assertEqual((response.status, response.getheader("Allow"), body), (405, "GET", b""))

    def test_http_player_page_and_replaced_archive(self):
        self.archive = self.root / "clip.mp4.archon"
        self.make_archive()
        connection = self.start_server()
        response, page = self.media(connection, path="/")
        self.assertEqual(response.status, 200)
        self.assertIn(b'<video controls', page)
        self.assertIn(b"clip.mp4", page)
        self.assertIn("default-src 'none'", response.getheader("Content-Security-Policy"))
        response, body = self.media(connection)
        self.assertEqual((response.getheader("Content-Type"), body), ("video/mp4", self.data))
        etag = response.getheader("ETag")
        replacement = b"replacement " * 40
        self.engine.compress(replacement, output_path=self.archive)
        response, body = self.media(connection, headers={"Range": "bytes=12-"})
        self.assertEqual((response.status, body), (206, replacement[12:]))
        self.assertNotEqual(response.getheader("ETag"), etag)

    def test_http_media_late_corruption_is_incomplete_response(self):
        self.make_archive()
        connection = self.start_server()
        self.assertEqual(self.media(connection, "HEAD")[0].status, 200)
        damaged = bytearray(self.archive.read_bytes())
        damaged[len(damaged) // 2] ^= 1
        self.archive.write_bytes(damaged)
        connection.request("GET", "/media")
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        with self.assertRaises(http.client.IncompleteRead):
            response.read()


if __name__ == "__main__":
    unittest.main()
