"""Check the offline function-task protocol without executing code from test packages."""
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import boxed
import judge
import linuxrunner
from function_grader import color_sample_feedback, grade_color, prepare_sources
from packages import COMPILERS, PackageError


class FunctionTaskTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.source = self.root / "student.cpp"
        self.source.write_bytes(b"submission")

    def report(self, number, count, report):
        inp = self.root / "task.in"
        inp.write_bytes(f"{number} {count}\r\n".encode())
        out = self.root / "report"
        out.write_bytes(report)
        return grade_color(inp, out, number)

    def test_public_diagnostics_only_supply_hints(self):
        hint = color_sample_feedback("debug\ncase 1: 0 queries\ncase 2: 42 queries")
        self.assertEqual(hint["queries"], 42)
        self.assertNotIn("score", hint)
        self.assertEqual(color_sample_feedback(""), {})

    def test_exact_integer_thresholds_and_worst_query_count(self):
        for k, expected in [(0, 94), (302, 94), (303, 93), (600, 66), (1000, 51),
                            (2000, 36), (5000, 23), (15000, 13)]:
            with self.subTest(k=k):
                value = self.report(3, 3, f"Accepted 0\r\nAccepted {k}\r\nAccepted 0\n".encode())
                self.assertEqual(value["queries"], k)
                self.assertEqual(value["max_score"], 94)
                self.assertEqual(value["score"], expected)
                self.assertEqual(value["status"], "AC" if k <= 302 else "PARTIAL")

    def test_incomplete_and_over_limit(self):
        for i, cap in enumerate((300, 2, 15000), 1):
            self.assertEqual(self.report(i, 1, f"Accepted {cap}".encode())["score"],
                             3 if i < 3 else 13)
            for answer in (b"", b"Accepted", b"Accepted 0 extra", b"Accepted 0 Accepted 1",
                           b"Accepted -1", b"Accepted 12_0", b"Wrong 0", b"Accepted " + b"9" * 100000,
                           f"Accepted {cap + 1}".encode()):
                result = self.report(i, 1, answer)
                self.assertEqual((result["status"], result["score"]), ("WA", 0))
        self.assertEqual(self.report(3, 2, b"Accepted 0\n")["score"], 0)
        self.assertEqual(self.report(3, 6, b"Accepted 0\n")["status"], "ERROR")

    def library(self, name):
        archive = ZipFile(BytesIO(), "w")
        self.addCleanup(archive.close)
        for folder in ("public", "official"):
            for file in (name + ".h", "grader.cpp", "gift_hash.h", "unexpected.h"):
                archive.writestr("prefix/" + folder + "/" + file, folder.encode())
        return SimpleNamespace(function=name, archive=archive, _prefix="prefix/", has_official=True)

    def test_staged_files_and_boxed_compile(self):
        executable = self.root / "build" / "solution"
        executable.parent.mkdir()
        (self.root / "grader.cpp").write_bytes(b"not part of the submission")
        for name in ("gift", "color"):
            pkg = self.library(name)
            for official in (True, False):
                directory = self.root / (name + str(official))
                main = prepare_sources(pkg, self.source, directory, official)
                names = {"main.cpp", "grader.cpp", name + ".h"}
                if name == "gift" and official:
                    names.add("gift_hash.h")
                self.assertEqual({x.name for x in directory.iterdir()}, names)
                self.assertEqual(main.read_bytes(), b"submission")
                self.assertEqual((directory / "grader.cpp").read_bytes(),
                                 b"official" if official else b"public")
                command = ["/usr/bin/g++", *COMPILERS["c++14"],
                           "./main.cpp", "./grader.cpp", "-o", str(executable)]
                with patch.object(boxed.shutil, "which", return_value="/usr/bin/bwrap"), \
                        patch.object(Path, "resolve", lambda path, **kw: path), \
                        patch.object(boxed.os, "access", return_value=True):
                    def assemble():
                        return boxed.boxed_argv(command, directory, "compile", executable,
                                                function=name, official=official)
                    argv = assemble()
                    self.assertEqual(argv[-4:], ["/src/main.cpp", "/src/grader.cpp", "-o", "/build/solution"])
                    exposed = {argv[i + 2] for i, v in enumerate(argv) if v == "--ro-bind"
                               and argv[i + 2].startswith("/src/")}
                    self.assertEqual(exposed, {"/src/" + f for f in names})
                    command[5] = "../other.cpp"
                    with self.assertRaises(ValueError):
                        assemble()
        with self.assertRaises(PackageError):
            prepare_sources(self.library("../other"), self.source, self.root / "bad", True)

    def test_partial_points_flow_through_full_judging(self):
        pkg = self.library("color")
        pkg.compiler, pkg.checker, pkg.file_io = "c++14", "noi-text", None
        pkg.full_score, pkg.n_tests = 100, 3
        pkg.score_parts = lambda _results, _total: {}
        pkg.limits = lambda i, extra: (7, 512, 64)

        def extract(i, folder, extra):
            inp = folder / "input.txt"
            inp.write_bytes(f"{i} 1\n".encode())
            return inp, folder / "answer.txt"

        def run(command, cwd, inp, out, err, *limits, **options):
            if "-o" in command:
                self.assertEqual(command[4:6], ["./main.cpp", "./grader.cpp"])
                self.assertEqual((cwd / "grader.cpp").read_bytes(), b"official")
                Path(command[-1]).touch()
            else:
                i = int(inp.read_bytes().split()[0])
                out.write_bytes(b"Accepted 600\n" if i == 3 else b"Accepted 2\n")
            return dict(status="OK", time_ms=1, memory_kb=1024, message="")

        pkg.extract = extract
        with patch.object(sys, "platform", "linux"), patch.object(judge.shutil, "which", return_value="g++"), \
                patch.object(judge, "Package", return_value=nullcontext(pkg)), \
                patch.object(linuxrunner, "run_program", side_effect=run):
            result = judge.evaluate(BytesIO(), self.source, "full")
            self.assertEqual((result["status"], result["score"]), ("PARTIAL", 72))
            self.assertEqual(result["score_parts"], {"subtask-1": 3, "subtask-2": 3, "subtask-3": 66})
            self.assertEqual(result["cases"][-1]["queries"], 600)
            pkg.has_official = False
            self.assertEqual(judge.evaluate(BytesIO(), self.source, "full")["status"], "ERROR")


if __name__ == "__main__":
    unittest.main()
