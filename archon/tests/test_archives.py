"""Foreign archives: detection, built-in readers, safe writing, backends.

The files in ``fixtures/archives`` were made by 7-Zip 26.00 (7z and zip),
RAR 6.24 (``v4.rar``) and RAR 7.12 (the rar5 ones) from the tree that
:func:`expected_tree` describes; the password is ``Secret``.
"""

import io
import json
import lzma
import os
import stat
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from archon import archives
from archon.archives import (ArchiveError, PasswordRequired, UnsafeArchive, UnsupportedArchive,
                             libarchive, tools)
from archon.archives.sevenzip import _x86_stage

FIXTURES = Path(__file__).parent / "fixtures" / "archives"
PROG = b"".join(b"\x55\x48\x89\xe5\xe8" + (index * 37).to_bytes(4, "little") + b"\x90\xc3"
                for index in range(300))
FILES = {
    "docs/readme.txt": b"ARCHON archive fixture\n" * 20,
    "docs/empty.txt": b"",
    "data/numbers.bin": bytes(range(256)) * 8,
    "bin/prog": PROG,
}


def expected_tree(names):
    return {name: FILES[name] for name in names}


def read_tree(root):
    found = {}
    for folder, _, files in os.walk(root):
        for name in files:
            path = Path(folder, name)
            if not path.is_symlink():
                found[path.relative_to(root).as_posix()] = path.read_bytes()
    return found


class ArchiveTestCase(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.work = Path(work.name)
        self.out = self.work / "out"
        self.out.mkdir()

    def leftovers(self):
        return [path.name for path in self.out.iterdir() if path.name.startswith(".archon-")]

    def extract(self, path, **options):
        result = archives.extract(path, self.out, **options)
        self.assertEqual(self.leftovers(), [])
        return result

    def extract_alone(self, path, **options):
        """Extract into a folder of its own: ``(result, root)``, ``root``
        being the folder that holds the archive's top-level entries."""
        folder = self.work / Path(path).name
        folder.mkdir()
        result = archives.extract(path, folder, **options)
        wrapped = result.output.name == archives.archive_stem(path)
        return result, result.output if wrapped else folder

    def builtin_only(self):
        """Run with the pure Python readers alone."""
        patches = (mock.patch.object(libarchive, "load", return_value=None),
                   mock.patch.object(tools, "available", return_value=[]))
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)


class DetectionTests(ArchiveTestCase):
    def test_formats_come_from_content_not_names(self):
        for name, fmt in (("lzma2.7z", "7z"), ("v4.rar", "rar"), ("v5.rar", "rar"), ("aes.zip", "zip")):
            copy = self.work / "renamed.bin"
            copy.write_bytes((FIXTURES / name).read_bytes())
            self.assertEqual(archives.detect(copy), fmt, name)
        tree = self.work / "tree"
        (tree / "d").mkdir(parents=True)
        (tree / "d" / "f.bin").write_bytes(os.urandom(300_000))
        for mode, fmt in (("w", "tar"), ("w:gz", "tar.gz"), ("w:bz2", "tar.bz2"), ("w:xz", "tar.xz")):
            target = self.work / f"t-{fmt}"
            with tarfile.open(target, mode) as archive:
                archive.add(tree, "tree")
            self.assertEqual(archives.detect(target), fmt)
        single = self.work / "notes.txt.xz"
        single.write_bytes(lzma.compress(b"notes " * 1000))
        self.assertEqual(archives.detect(single), "xz")
        text = self.work / "plain.txt"
        text.write_text("just text\n")
        self.assertIsNone(archives.detect(text))
        own = self.work / "a.archon"
        own.write_bytes(b"ARCHON\x00\x02" + bytes(64))
        self.assertEqual(archives.detect(own), "archon")
        with self.assertRaises(UnsupportedArchive):
            archives.extract(own, self.out)

    def test_names(self):
        for name in ("a.zip", "B.RAR", "c.tar.gz", "d.tgz", "e.7z", "f.7z.001", "g.part2.rar", "h.txt.zst"):
            self.assertTrue(archives.is_archive_name(name), name)
        for name in ("a.docx", "b.jar", "c.deb", "d.tar.archon", "e.txt", "f.001"):
            self.assertFalse(archives.is_archive_name(name), name)
        self.assertEqual(archives.archive_stem("photos.tar.gz"), "photos")
        self.assertEqual(archives.archive_stem("set.part1.rar"), "set")
        self.assertEqual(archives.archive_stem("big.7z.001"), "big")
        self.assertEqual(archives.archive_stem("notes.txt.gz"), "notes.txt")
        self.assertEqual(archives.archive_stem("Projet.ZIP"), "Projet")


class BuiltinTests(ArchiveTestCase):
    def setUp(self):
        super().setUp()
        self.builtin_only()

    def test_7z_methods(self):
        cases = {
            "lzma2.7z": ["docs/readme.txt", "docs/empty.txt", "data/numbers.bin", "bin/prog"],
            "lzma_bcj.7z": ["docs/readme.txt", "docs/empty.txt", "bin/prog"],
            "deflate.7z": ["docs/readme.txt", "docs/empty.txt", "data/numbers.bin"],
            "bzip2.7z": ["docs/readme.txt", "docs/empty.txt", "data/numbers.bin"],
            "delta.7z": ["data/numbers.bin"],
            "copy.7z": ["docs/readme.txt", "docs/empty.txt"],
        }
        for name, files in cases.items():
            with self.subTest(name):
                result, out = self.extract_alone(FIXTURES / name)
                self.assertEqual((result.backend, result.format), ("python", "7z"))
                self.assertEqual(read_tree(out), expected_tree(files))
        tree = self.work / "lzma2.7z" / "lzma2"
        self.assertEqual(sorted(path.name for path in tree.iterdir()), ["bin", "data", "docs", "emptydir", "link"])
        self.assertTrue((tree / "emptydir").is_dir())
        self.assertEqual(os.readlink(tree / "link"), "docs/readme.txt")
        if os.name == "posix":
            self.assertTrue(os.stat(tree / "bin" / "prog").st_mode & stat.S_IXUSR)
        self.assertEqual(os.stat(tree / "docs" / "readme.txt").st_mtime, 1700000000)

    def test_7z_listing_and_test(self):
        listing = archives.entries(FIXTURES / "lzma2.7z")
        kinds = {entry.name: entry.kind for entry in listing.entries}
        self.assertEqual(kinds["emptydir"], "dir")
        self.assertEqual(kinds["link"], "symlink")
        self.assertEqual({entry.name: entry.size for entry in listing.entries if entry.kind == "file"},
                         {name: len(data) for name, data in FILES.items()})
        report = archives.test(FIXTURES / "lzma2.7z")
        self.assertEqual((report.files, report.bytes), (4, sum(map(len, FILES.values()))))

    def test_7z_damage_is_detected(self):
        data = bytearray((FIXTURES / "copy.7z").read_bytes())
        data[40] ^= 0xFF
        damaged = self.work / "damaged.7z"
        damaged.write_bytes(bytes(data))
        with self.assertRaisesRegex(ArchiveError, "CRC"):
            archives.extract(damaged, self.out)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_unsupported_7z_methods_explain_what_to_install(self):
        for name in ("ppmd.7z", "arm64.7z", "v5.rar"):
            with self.subTest(name), self.assertRaisesRegex(UnsupportedArchive, "install"):
                archives.extract(FIXTURES / name, self.out)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_zip_passwords(self):
        archive = FIXTURES / "zipcrypto.zip"
        with self.assertRaises(PasswordRequired) as caught:
            archives.extract(archive, self.out)
        self.assertFalse(caught.exception.wrong)
        with self.assertRaises(PasswordRequired) as caught:
            archives.extract(archive, self.out, password="nope")
        self.assertTrue(caught.exception.wrong)
        result = self.extract(archive, password="Secret")
        self.assertEqual(read_tree(self.out), expected_tree(["docs/readme.txt", "docs/empty.txt"]))
        self.assertEqual(result.output, self.out / "docs")

    def test_publishing_and_overwrite(self):
        single = self.work / "one.zip"
        with zipfile.ZipFile(single, "w") as archive:
            archive.writestr("report.txt", "v1")
        self.assertEqual(self.extract(single).output, self.out / "report.txt")
        self.assertEqual(self.extract(single).output, self.out / "report (1).txt")
        self.assertEqual(self.extract(single, overwrite=True).output, self.out / "report.txt")
        many = self.work / "Projet.tar.gz"
        with tarfile.open(many, "w:gz") as archive:
            for name in ("a.txt", "b.txt"):
                info = tarfile.TarInfo(name)
                info.size = 1
                archive.addfile(info, io.BytesIO(b"x"))
        self.assertEqual(self.extract(many).output, self.out / "Projet")
        self.assertEqual(self.extract(many, overwrite=True).output, self.out / "Projet (1)")
        stream = self.work / "notes.txt.xz"
        stream.write_bytes(lzma.compress(b"notes " * 1000))
        result = self.extract(stream)
        self.assertEqual((result.output.name, result.output.read_bytes()), ("notes.txt", b"notes " * 1000))

    def test_tar_links_and_specials(self):
        archive = self.work / "links.tar"
        with tarfile.open(archive, "w") as tar:
            info = tarfile.TarInfo("d/file.txt")
            info.size = 4
            tar.addfile(info, io.BytesIO(b"data"))
            for name, kind, target in (("d/hard", tarfile.LNKTYPE, "d/file.txt"),
                                       ("d/soft", tarfile.SYMTYPE, "file.txt"),
                                       ("d/fifo", tarfile.FIFOTYPE, "")):
                info = tarfile.TarInfo(name)
                info.type, info.linkname = kind, target
                tar.addfile(info)
        result = self.extract(archive)
        self.assertEqual(result.output, self.out / "d")
        self.assertEqual((self.out / "d" / "hard").read_bytes(), b"data")
        self.assertEqual(os.readlink(self.out / "d" / "soft"), "file.txt")
        self.assertFalse(os.path.lexists(self.out / "d" / "fifo"))
        self.assertEqual((result.files, result.skipped), (2, 1))


class SafetyTests(ArchiveTestCase):
    def setUp(self):
        super().setUp()
        self.builtin_only()

    def tar(self, *members):
        archive = self.work / "evil.tar"
        with tarfile.open(archive, "w") as tar:
            for name, kind, target in members:
                info = tarfile.TarInfo(name)
                info.type, info.linkname = kind, target
                data = b"" if kind != tarfile.REGTYPE else b"pwned"
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        return archive

    def assertRefused(self, archive):
        with self.assertRaises(UnsafeArchive):
            archives.extract(archive, self.out)
        self.assertEqual(list(self.out.iterdir()), [])
        self.assertFalse((self.work / "pwned").exists())

    def test_parent_paths_are_refused(self):
        archive = self.work / "evil.zip"
        with zipfile.ZipFile(archive, "w") as zipped:
            zipped.writestr("ok.txt", "fine")
            zipped.writestr("../pwned", "bad")
        self.assertRefused(archive)
        self.assertRefused(self.tar(("a/../../pwned", tarfile.REGTYPE, "")))

    def test_links_must_stay_inside(self):
        self.assertRefused(self.tar(("link", tarfile.SYMTYPE, "../pwned")))
        self.assertRefused(self.tar(("link", tarfile.SYMTYPE, "/etc/passwd")))
        # a link to a shallower folder, then a link through it
        self.assertRefused(self.tar(("d/e/up", tarfile.SYMTYPE, "../.."),
                                    ("d/e/up/x", tarfile.SYMTYPE, "../pwned")))

    def test_link_through_a_file_link_is_refused(self):
        # What Windows does with a folder link created as a file link: the
        # second link sits "inside" a link that is not a directory.
        self.assertRefused(self.tar(("f", tarfile.REGTYPE, ""), ("d/e/up", tarfile.SYMTYPE, "../../f"),
                                    ("d/e/up/x", tarfile.SYMTYPE, "../pwned")))

    def test_absolute_names_become_relative(self):
        result = self.extract(self.tar(("/tmp/pwned", tarfile.REGTYPE, "")))
        self.assertEqual((result.output / "pwned").read_bytes(), b"pwned")
        self.assertEqual(result.output, self.out / "tmp")

    def test_size_limit(self):
        archive = self.work / "big.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as zipped:
            zipped.writestr("zeros", bytes(5_000_000))
        with self.assertRaisesRegex(ArchiveError, "beyond"):
            archives.extract(archive, self.out, max_bytes=1_000_000)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_progress_exceptions_pass_through(self):
        class Stop(Exception):
            pass

        archive = self.work / "big.zip"
        with zipfile.ZipFile(archive, "w") as zipped:
            zipped.writestr("random", os.urandom(4_000_000))
        seen = []

        def progress(done):
            seen.append(done)
            raise Stop()

        with self.assertRaises(Stop):
            archives.extract(archive, self.out, progress=progress)
        self.assertEqual(len(seen), 1)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_a_failing_reader_falls_back(self):
        archive = self.work / "a.zip"
        with zipfile.ZipFile(archive, "w") as zipped:
            zipped.writestr("a.txt", "a")
        fallback = mock.Mock()
        fallback.name = "fallback"
        fallback.read.return_value = iter([(archives.Entry("a.txt"), iter([b"from fallback"]))])
        with mock.patch.object(archives._Builtin, "read", side_effect=lambda *args: 1 / 0), \
                mock.patch.object(archives, "_backends", return_value=[archives._Builtin(), fallback]):
            result = self.extract(archive)
        self.assertEqual((result.backend, result.output.read_bytes()), ("fallback", b"from fallback"))


class SevenZipFilterTests(unittest.TestCase):
    def test_x86_filter_matches_liblzma(self):
        data = (PROG + bytes(range(256))) * 50
        encoded = lzma.compress(data, format=lzma.FORMAT_RAW,
                                filters=[{"id": lzma.FILTER_X86}, {"id": lzma.FILTER_LZMA2}])
        filtered = lzma.decompress(encoded, format=lzma.FORMAT_RAW, filters=[{"id": lzma.FILTER_LZMA2}])
        self.assertNotEqual(filtered, data)
        for size in (1, 3, 4096, len(filtered)):
            chunks = [filtered[index:index + size] for index in range(0, len(filtered), size)]
            self.assertEqual(b"".join(_x86_stage(iter(chunks))), data, size)


class VolumeTests(ArchiveTestCase):
    def test_sets_are_found_from_any_volume(self):
        names = ["a.part1.rar", "a.part2.rar", "b.part01.rar", "b.part02.rar", "c.rar", "c.r00", "c.r01",
                 "d.7z.001", "d.7z.002", "e.zip.001", "f.rar", "g.part2.rar", "g.part3.rar"]
        for name in names:
            (self.work / name).write_bytes(b"")
        sets = {"a": ["a.part1.rar", "a.part2.rar"], "b": ["b.part01.rar", "b.part02.rar"],
                "c": ["c.rar", "c.r00", "c.r01"], "d": ["d.7z.001", "d.7z.002"]}
        for name in names:
            with self.subTest(name):
                found = [path.name for path in archives.volumes(self.work / name)]
                self.assertEqual(found, sets.get(name[0], [name]))

    def test_split_7z_and_zip_need_no_tool(self):
        self.builtin_only()
        parts = self.work / "parts"
        parts.mkdir()
        for fixture in ("lzma2.7z", "zipcrypto.zip"):
            data = (FIXTURES / fixture).read_bytes()
            third = len(data) // 3 + 1
            for index in range(3):
                (parts / f"{fixture}.{index + 1:03d}").write_bytes(data[index * third:(index + 1) * third])
            with self.subTest(fixture):
                result, out = self.extract_alone(parts / f"{fixture}.002", password="Secret")
                self.assertEqual(result.backend, "python")
                expected = expected_tree(FILES) if fixture == "lzma2.7z" else \
                    expected_tree(["docs/readme.txt", "docs/empty.txt"])
                self.assertEqual(read_tree(out), expected)
                listed = archives.entries(parts / f"{fixture}.001", password="Secret").entries
                self.assertTrue({"docs/readme.txt", "docs/empty.txt"} <= {entry.name for entry in listed})


@unittest.skipIf(libarchive.load() is None, "libarchive is not installed")
class LibarchiveTests(ArchiveTestCase):
    def setUp(self):
        super().setUp()
        patch = mock.patch.object(tools, "available", return_value=[])
        patch.start()
        self.addCleanup(patch.stop)

    def test_rar_and_other_7z_methods(self):
        all_files = ["docs/readme.txt", "docs/empty.txt", "data/numbers.bin", "bin/prog"]
        for name, files in (("v4.rar", all_files), ("v5.rar", all_files),
                            ("ppmd.7z", ["docs/readme.txt", "docs/empty.txt"]), ("arm64.7z", ["bin/prog"])):
            with self.subTest(name):
                result, out = self.extract_alone(FIXTURES / name)
                self.assertTrue(result.backend.startswith("libarchive"))
                self.assertEqual(read_tree(out), expected_tree(files))
                if name.endswith(".rar"):
                    self.assertEqual(os.readlink(result.output / "link"), "docs/readme.txt")
                    self.assertTrue((result.output / "emptydir").is_dir())

    def test_aes_zip(self):
        with self.assertRaises(PasswordRequired):
            archives.extract(FIXTURES / "aes.zip", self.out)
        result = self.extract(FIXTURES / "aes.zip", password="Secret")
        self.assertEqual(read_tree(result.output.parent),
                         expected_tree(["docs/readme.txt", "docs/empty.txt"]))
        listing = archives.entries(FIXTURES / "v5.rar")
        self.assertIn(("link", "symlink"), [(entry.name, entry.kind) for entry in listing.entries])

    def test_encrypted_rar_needs_a_tool(self):
        with self.assertRaisesRegex(UnsupportedArchive, "unrar"):
            archives.extract(FIXTURES / "v5_enc.rar", self.out)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_rar_volumes(self):
        for part in (1, 3):
            with self.subTest(part):
                result, out = self.extract_alone(FIXTURES / f"vol4.part{part}.rar")
                self.assertEqual(read_tree(out), expected_tree(["data/numbers.bin", "bin/prog"]))

    def test_a_missing_volume_is_an_error_not_a_shorter_file(self):
        for present in ((1,), (1, 2)):
            with self.subTest(present):
                folder = self.work / f"set{len(present)}"
                folder.mkdir()
                for part in present:
                    (folder / f"vol4.part{part}.rar").write_bytes((FIXTURES / f"vol4.part{part}.rar").read_bytes())
                with self.assertRaises(ArchiveError):
                    archives.extract(folder / "vol4.part1.rar", self.out)
                with self.assertRaises(ArchiveError):
                    archives.test(folder / "vol4.part1.rar")
                self.assertEqual(list(self.out.iterdir()), [])


class ToolTests(ArchiveTestCase):
    def tool(self, kind):
        path = kind.locate()
        if path is None:
            self.skipTest(f"{kind.name} is not installed")
        return kind(path)

    def check(self, kind, archive, files, password=None):
        tool = self.tool(kind)
        with mock.patch.object(libarchive, "load", return_value=None), \
                mock.patch.object(archives, "_Builtin", mock.Mock(return_value=mock.Mock(
                    handles=mock.Mock(return_value=False)))), \
                mock.patch.object(tools, "available", return_value=[tool]):
            if password:
                with self.assertRaises(PasswordRequired):
                    archives.extract(FIXTURES / archive, self.out)
            result, root = self.extract_alone(FIXTURES / archive, password=password)
            self.assertEqual(result.backend, tool.name)
            self.assertEqual(read_tree(root), expected_tree(files))
            names = {entry.name for entry in archives.entries(FIXTURES / archive, password=password).entries}
            self.assertTrue(set(files) <= names, names)

    def test_tool_output_line_endings_are_normalised(self):
        # Windows tools write \r\n; listings are parsed on "\n" and blank lines.
        script = "import sys; sys.stdout.buffer.write(b'Path = a\\r\\n\\r\\nPath = b\\r\\n\\rc')"
        code, output = tools._run([sys.executable, "-c", script])
        self.assertEqual((code, output), (0, "Path = a\n\nPath = b\n\nc"))

    def test_7zip(self):
        self.check(tools.SevenZipTool, "aes_headers.7z", ["docs/readme.txt", "docs/empty.txt"], "Secret")

    def test_unrar(self):
        self.check(tools.UnrarTool, "v5_hp.rar", ["docs/readme.txt", "docs/empty.txt"], "Secret")

    def test_bsdtar(self):
        self.check(tools.BsdtarTool, "deflate.7z", ["docs/readme.txt", "docs/empty.txt", "data/numbers.bin"])


class FailureMessageTests(unittest.TestCase):
    def test_backend_names_are_not_repeated(self):
        output = ("bsdtar: The archive header is encrypted, but currently not supported\n"
                  "bsdtar: Error exit delayed from previous errors.\n")
        with self.assertRaises(UnsupportedArchive) as caught:
            tools.BsdtarTool("/usr/bin/bsdtar")._check(1, output, None)
        self.assertEqual(str(caught.exception),
                         "bsdtar: The archive header is encrypted, but currently not supported")
        error = archives._failure("7z", [
            ("libarchive 3.8.5", UnsupportedArchive("libarchive: Encryption is not supported")),
            ("bsdtar", caught.exception)])
        self.assertIn("(libarchive 3.8.5: Encryption is not supported; bsdtar: The archive header",
                      str(error))


class CommandLineTests(ArchiveTestCase):
    def setUp(self):
        super().setUp()
        self.builtin_only()

    def run_cli(self, *args, env=None):
        from click.testing import CliRunner

        from archon.cli.archon_cli import cli

        environment = {"ARCHON_ARCHIVE_PASSWORD": None, **(env or {})}
        return CliRunner().invoke(cli, [str(arg) for arg in args], env=environment)

    def test_extract_lists_and_tests(self):
        result = self.run_cli("extract", FIXTURES / "lzma2.7z", "-o", self.out)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("Extracted:", result.stdout)
        self.assertEqual(read_tree(self.out / "lzma2"), expected_tree(FILES))
        listing = self.run_cli("extract", "--list", "--json", FIXTURES / "lzma2.7z")
        names = {entry["name"] for entry in json.loads(listing.stdout)[0]["entries"]}
        self.assertTrue(set(FILES) <= names, names)
        plain = self.run_cli("extract", "--list", FIXTURES / "lzma2.7z")
        self.assertIn("link (symbolic link)", plain.stdout)
        self.assertNotIn("None", plain.stdout)
        checked = self.run_cli("extract", "--test", "--json", FIXTURES / "lzma2.7z")
        self.assertEqual(json.loads(checked.stdout)[0]["files"], len(FILES))

    def test_password_and_failures(self):
        locked = self.run_cli("extract", FIXTURES / "zipcrypto.zip", "-o", self.out)
        self.assertEqual(locked.exit_code, 1)
        self.assertIn("--password", locked.stderr)
        opened = self.run_cli("extract", FIXTURES / "zipcrypto.zip", "-o", self.out,
                              env={"ARCHON_ARCHIVE_PASSWORD": "Secret"})
        self.assertEqual(opened.exit_code, 0, opened.output)
        self.assertEqual(read_tree(self.out), {name: FILES[name] for name in FILES
                                               if name.startswith("docs/")})
        wrong = self.run_cli("extract", "--json", "-p", "nope", FIXTURES / "zipcrypto.zip",
                             FIXTURES / "lzma2.7z", "-o", self.out)
        self.assertEqual(wrong.exit_code, 1)
        reports = json.loads(wrong.stdout)
        self.assertEqual(reports[0]["kind"], "PasswordRequired")
        self.assertEqual(reports[1]["files"], len(FILES))

    def test_decompress_hands_foreign_archives_to_extract(self):
        result = self.run_cli("decompress", FIXTURES / "lzma2.7z", "-o", self.out)
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("not an ARCHON file", result.stderr)
        self.assertEqual(read_tree(self.out / "lzma2"), expected_tree(FILES))

    def test_convert(self):
        result = self.run_cli("convert", FIXTURES / "lzma2.7z", "-o", self.out, "-m", "fast")
        self.assertEqual(result.exit_code, 0, result.output)
        self.assertEqual(sorted(path.name for path in self.out.iterdir()), ["lzma2.tar.archon"])
        restored = self.work / "lzma2.tar"
        back = self.run_cli("decompress", self.out / "lzma2.tar.archon", "-o", restored)
        self.assertEqual(back.exit_code, 0, back.output)
        with tarfile.open(restored) as archive:
            found = {member.name: archive.extractfile(member).read()
                     for member in archive.getmembers() if member.isfile()}
        self.assertEqual(found, {f"lzma2/{name}": data for name, data in FILES.items()})


if __name__ == "__main__":
    unittest.main()


class RarEncryptionScanTests(unittest.TestCase):
    """archon.archives.rar tells encrypted RAR archives from damaged ones."""

    def test_fixtures(self):
        from archon.archives import rar
        expected = {"v4.rar": False, "v5.rar": False, "v5_enc.rar": True, "v5_hp.rar": True,
                    "vol4.part1.rar": False}
        for name, value in expected.items():
            with self.subTest(name):
                self.assertIs(rar.encrypted(FIXTURES / name), value)

    def test_hostile_or_foreign_input_is_not_encrypted(self):
        from archon.archives import rar
        source = (FIXTURES / "v5_enc.rar").read_bytes()
        samples = [b"", b"not a rar", rar.RAR5_SIGNATURE, rar.RAR5_SIGNATURE + b"\xff" * 64,
                   rar.RAR4_SIGNATURE + b"\0" * 3, source[:12]]
        with tempfile.TemporaryDirectory() as folder:
            for index, data in enumerate(samples):
                path = Path(folder) / f"{index}.rar"
                path.write_bytes(data)
                with self.subTest(index):
                    self.assertFalse(rar.encrypted(path))
            self.assertFalse(rar.encrypted(Path(folder) / "missing.rar"))
