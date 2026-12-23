"""Regression tests for per-case stack limits on all contestant builds."""
from io import BytesIO
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import judge
import linuxrunner
from packages import COMPILERS


def problem(compiler):
    buf = BytesIO()
    with ZipFile(buf, "w") as z:
        z.writestr("problem.conf", (
            "use_builtin_judger on\nuse_builtin_checker ncmp\n"
            "n_tests 2\nn_ex_tests 1\nn_sample_tests 1\n"
            "memory_limit 1024\nmemory_limit_2 256\n"
            "selfeval_compiler " + compiler + "\n"))
        for stem in ("1", "2", "ex_1"):
            z.writestr(stem + ".in", "")
            z.writestr(stem + ".ans", "42\n")
    buf.seek(0)
    return buf


class StackLimitTests(unittest.TestCase):
    def test_judge_per_case_limits(self):
        # Use an actual package. Substitute only the OS-specific subprocesses.
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "main.cpp"
            src.write_text("int main(){}")
            def run(argv, cwd, inp, out, err, seconds, mb, output, *, stack_by_memory=False):
                if "-o" in argv:
                    self.assertFalse(stack_by_memory)
                    Path(argv[-1]).touch()
                else:
                    seen.append((mb, stack_by_memory))
                    out.write_bytes(b"42\n")
                return dict(status="OK", time_ms=1, memory_kb=1, message="")

            with patch.object(sys, "platform", "linux"), patch("judge.shutil.which", return_value="/usr/bin/g++"), \
                    patch("boxed.boxed_argv", side_effect=lambda cmd, *args: cmd), \
                    patch.object(linuxrunner, "run_program", side_effect=run):
                for compiler in COMPILERS:
                    for mode, boxed, budgets in (("samples", False, [1024]),
                                                ("full", True, [1024, 256, 1024])):
                        with self.subTest(compiler=compiler, mode=mode):
                            seen = []
                            result = judge.evaluate(problem(compiler), src, mode, boxed=boxed)
                            self.assertEqual(result["status"], "AC", result)
                            self.assertEqual(seen, [(mb, True) for mb in budgets])

    def test_prlimit_argv(self):
        # Inspect the exact command before Popen, including a low inherited soft limit.
        class Captured(Exception):
            pass
        mib = 1024 * 1024
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            (path / "in").touch()
            for boxed in (False, True):
                for hard, expected in ((-1, 1024), (2048 * mib, 1024), (64 * mib, 64)):
                    with self.subTest(boxed=boxed, hard=hard):
                        resource = SimpleNamespace(RLIM_INFINITY=-1, RLIMIT_STACK=3,
                                                   getrlimit=lambda key: (8 * mib, hard))
                        with patch.dict(sys.modules, resource=resource), \
                                patch.object(os, "sysconf", return_value=4096, create=True), \
                                patch("linuxrunner.shutil.which", return_value="/usr/bin/prlimit"), \
                                patch("linuxrunner._boxed_process_limit", return_value=128), \
                                patch("linuxrunner.subprocess.Popen", side_effect=Captured) as popen:
                            with self.assertRaises(Captured):
                                linuxrunner._run_metered(SimpleNamespace(argv=["meter", "solution"]),
                                    SimpleNamespace(fileno=lambda: 7), boxed, path, path / "in",
                                    path / "out", path / "err", 1, 1024, 64, True)
                            args = popen.call_args[0][0]
                            self.assertIn("--as=" + str(1024 * mib), args)
                            self.assertEqual([arg for arg in args if arg.startswith("--stack=")],
                                             ["--stack=" + str(expected * mib)])

    @unittest.skipUnless(sys.platform.startswith("linux"), "requires Linux prlimit and wait4")
    def test_linux_actual_stack(self):
        import resource
        hard = resource.getrlimit(resource.RLIMIT_STACK)[1]
        if hard != resource.RLIM_INFINITY and hard < 256 * 1024 * 1024:
            self.skipTest("system stack hard limit below 256 MiB")
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "main.cpp"
            src.write_text(r"""
#include <sys/resource.h>
#include <cstdio>
int main() {
    struct rlimit stack, address;
    if (getrlimit(RLIMIT_STACK, &stack) || getrlimit(RLIMIT_AS, &address)) return 1;
    if (stack.rlim_cur != (256UL << 20) || address.rlim_cur != stack.rlim_cur) return 2;
    volatile char space[12 << 20];
    for (unsigned i = 0; i < sizeof space; i += 4096) space[i] = 42;
    std::printf("%d\n", int(space[0]));
}
""", encoding="ascii")
            for compiler in COMPILERS:
                with self.subTest(compiler=compiler):
                    result = judge.evaluate(problem(compiler), src, "full", case_number=2)
                    self.assertEqual(result["status"], "AC", result)


if __name__ == "__main__":
    unittest.main()
