"""Custom interactive packages, distribution and grading boundaries."""
from io import BytesIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from packages import Package, PackageError
from studio_data import build_data_package
from exam import Exam, build_exam, student_result, public_samples
import judge
import boxed
import linuxrunner
import duplex


class CustomLibraries(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in ("tests", "samples", "public", "official"):
            (self.root / name).mkdir()
        for name, data, ans in (("tests", "91 71", "162"), ("samples", "3 4", "7")):
            (self.root / name / "1.in").write_text(data)
            (self.root / name / "1.ans").write_text(ans)
        for name in ("official", "public"):
            folder = self.root / name
            for source in ("interactor.cpp", "grader.cpp"):
                (folder / source).write_bytes((name + " source").encode())
            (folder / "demo.h").write_bytes(b"int solve();")
        for file in ("test.py", "demo.cpp", "readme.txt", "extra.h"):
            (self.root / "public" / file).write_bytes(b"public draft")
        self.z = self.root / "task.zip"
        self.submission = self.root / "public/demo.cpp"

    def build(self, kind="stdio", name="demo", **kw):
        return build_data_package(self.z, self.root / "tests", self.root / "samples",
                                  interaction=kind, library_dir=self.root, basename=name, **kw)

    def test_public_private_boundary_and_library_selection(self):
        for kind, src in (("stdio", "interactor.cpp"), ("function", "grader.cpp")):
            self.build(kind)
            with Package(self.z) as p:
                self.assertTrue(p.has_official)
                self.assertEqual(p.library, "demo")
                self.assertEqual(p.archive.read("official/" + src), b"official source")
                public = public_samples(p)
            with Package(BytesIO(public)) as p:
                self.assertFalse(p.has_official)
                self.assertEqual(p.public_files[src], b"public source")
                self.assertNotIn("test.py", p.public_files)
                self.assertNotIn("extra.h", p.public_files)
                self.assertEqual(p.archive.read("ex_1.in"), b"3 4")
                self.assertFalse(any(f.startswith("official/") for f in p.archive.namelist()))
                self.assertNotIn("1.in", p.archive.namelist())
            with patch.object(sys, "platform", "linux"), patch.object(judge.shutil, "which", return_value="g++"):
                self.assertEqual(judge.evaluate(BytesIO(public), self.submission, "full")["status"], "ERROR")

    def test_reject_bad_config_or_mixed_archives(self):
        self.build()
        original = self.z.read_bytes()
        with self.assertRaises(ValueError):
            self.build(file_io="travel")
        with self.assertRaises(ValueError):
            self.build(name="../x")
        (self.root / "official/demo.h").write_bytes(b"different")
        with self.assertRaises(PackageError):
            self.build("function")
        self.assertEqual(self.z.read_bytes(), original)
        for bad in ("public/script.py", "official/other.h", "official/../arbitrary"):
            with ZipFile(self.z, "a") as archive:
                archive.writestr(bad, "unexpected")
            with self.assertRaises(PackageError):
                Package(self.z)
            self.z.write_bytes(original)

    def test_version_gate_and_matching_basename(self):
        self.build()
        (self.root / "doc.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")
        row = dict(id="A", title="Ask", pdf="doc.pdf", data="task.zip")
        spec = dict(style="ioi", title="Demo", pdf="doc.pdf", problems=[row])
        config = self.root / "contest.json"
        exam_path = self.root / "example.seexam"
        config.write_text(json.dumps(spec))
        build_exam(config, exam_path)
        e = Exam(exam_path)
        self.assertEqual(e.manifest["format"], "selfeval/1+interactive")
        self.assertEqual(e.basenames["A"], "demo")
        self.assertEqual(e.problems[0]["interaction"], "stdio")
        row["basename"] = "other"
        config.write_text(json.dumps(spec))
        with self.assertRaises(ValueError):
            build_exam(config, exam_path)

    def test_only_peer_sees_data(self):
        program = self.root / "program"
        program.write_bytes(b"binary")
        for f in ("input.txt", "answer.txt"):
            (self.root / f).write_text("private")
        with patch.object(boxed.shutil, "which", return_value="/usr/bin/bwrap"):
            a = boxed.boxed_argv([program], self.root, "run", program)
            b = boxed.boxed_argv([program], self.root, "run", program, interactor=True)
            for name in ("input.txt", "answer.txt"):
                self.assertNotIn(str(self.root / name), a)
                index = b.index(str(self.root / name))
                self.assertEqual(b[index-1], "--ro-bind")
                self.assertEqual(b[index+1], "/problem/" + name)

    def test_enforced_isolation_and_statuses(self):
        self.build()
        with Package(self.z) as p:
            samples = public_samples(p)
        builds = []
        def compile(argv, cwd, *_args):
            path = Path(argv[4])
            if path.name == "interactor.cpp":
                builds.append((cwd / path).read_bytes())
            Path(argv[-1]).touch()
            return {"status": "OK"}
        def isolate(argv, cwd, phase, exe, *args, **options):
            if phase == "run":
                return ["sandbox", "peer" if options.get("interactor") else "player"]
            return argv
        def run(player, interactor, cwd, peer_cwd, *args, **kwargs):
            self.assertEqual(player, ["sandbox", "player"])
            self.assertEqual(interactor, ["sandbox", "peer"])
            self.assertNotEqual(cwd, peer_cwd)
            self.assertTrue((peer_cwd / "answer.txt").is_file())
            return dict(status=status, message="交互等待超时，hidden-data", time_ms=1, memory_kb=2)
        with patch.object(sys, "platform", "linux"), patch.object(judge.shutil, "which", return_value="g++"), \
                patch.object(linuxrunner, "run_program", side_effect=compile), \
                patch.object(boxed, "boxed_argv", side_effect=isolate), \
                patch.object(duplex, "run_interactive", side_effect=run):
            status = "AC"
            self.assertEqual(judge.evaluate(BytesIO(samples), self.submission, "samples")["status"], "AC")
            for status in ("AC", "WA", "TLE", "CANCELLED", "ERROR"):
                result = judge.evaluate(self.z, self.submission, "full")
                self.assertEqual(result["status"], status)
                self.assertEqual(result["score"], 100 if status == "AC" else 0)
                if status == "TLE":
                    class E:
                        style = "ioi"
                    feedback = student_result(E(), result)
                    self.assertIn("交互等待超时", feedback["summary"])
                    self.assertNotIn("hidden-data", repr(feedback))
        self.assertEqual(builds, [b"public source"] + [b"official source"] * 5)


if __name__ == "__main__":
    unittest.main()
