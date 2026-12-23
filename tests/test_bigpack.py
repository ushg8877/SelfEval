"""Compatibility and bounded-memory tests for the official data reader."""
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import exam


class OfficialArchiveTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "test.seexam"
        self.raw = json.dumps(dict(format="selfeval/1", style="standard", title="Test",
                                  problems=[dict(id="A", title="Problem", samples=0)])).encode()
        self.key = os.urandom(32)
        self.prefix = os.urandom(28)

    def envelope(self, count, key=None):
        problem = BytesIO()
        with ZipFile(problem, "w") as member:
            member.writestr("1.in", b"x" * count)
            member.writestr("1.ans", b"OK\n")
        data = BytesIO()
        with ZipFile(data, "w") as tests:
            tests.writestr("A.zip", problem.getvalue())
        # Version 1.4.2 and earlier encrypt the test ZIP in a single call.
        return self.prefix + AESGCM(key or self.key).encrypt(self.prefix[16:], data.getvalue(), self.raw)

    def test_memory_and_disk_paths(self):
        for n, use_memory in ((31, True), (2 * exam._TEST_BLOCK + 7, False)):
            with self.subTest(length=n), patch.object(exam, "_MEMORY_ZIP_LIMIT", 4096):
                self.path.unlink(missing_ok=True)
                exam.write_player_pack(self.path, self.raw, self.envelope(n), self.key, [])
                player = exam.Exam(self.path)
                inputs = []

                def evaluate(stream, source, mode, **options):
                    inputs.append(stream)
                    self.assertEqual(isinstance(stream, BytesIO), use_memory)
                    self.assertTrue(options["boxed"])
                    self.assertEqual(mode, "full")
                    with ZipFile(stream) as z:
                        self.assertEqual(z.read("1.ans"), b"OK\n")
                        self.assertEqual(z.getinfo("1.in").file_size, n)
                        self.assertIsNone(z.testzip())
                    return {"status": "AC"}

                with player.test_archive() as tests, patch("judge.evaluate", side_effect=evaluate):
                    buf = tests.fp
                    self.assertEqual(isinstance(buf, BytesIO), use_memory)
                    result = exam._official_result(tests, "A", "test.cpp")
                    self.assertEqual(result["status"], "AC")
                    self.assertTrue(inputs[0].closed)
                self.assertTrue(buf.closed)

    def test_authentication_before_zip_access_and_cleanup(self):
        sealed = self.envelope(1024)
        for bad in (sealed[:-1] + bytes([sealed[-1] ^ 1]), sealed[:-1], sealed[:32]):
            self.path.unlink(missing_ok=True)
            exam.write_player_pack(self.path, self.raw, bad, self.key, [])
            player = exam.Exam(self.path)
            buf = tempfile.TemporaryFile()
            with patch.object(exam, "_test_buffer", return_value=buf):
                with self.assertRaisesRegex(ValueError, "无法验证正式数据"):
                    with player.test_archive():
                        self.fail("archive available before authentication")
            self.assertTrue(buf.closed)

    def test_legacy_credential(self):
        key = exam.derive("sample credential", self.prefix[:16])
        with ZipFile(self.path, "w") as z:
            z.writestr("manifest.json", self.raw)
            z.writestr("tests.sealed", self.envelope(3, key))
        player = exam.Exam(self.path)
        with self.assertRaisesRegex(ValueError, "旧版"):
            with player.test_archive():
                self.fail("missing credential")
        with self.assertRaisesRegex(ValueError, "无法验证正式数据"):
            with player.test_archive("wrong sample credential"):
                self.fail("invalid credential")
        with player.test_archive("sample credential") as z:
            self.assertEqual(z.namelist(), ["A.zip"])


if __name__ == "__main__":
    unittest.main()
