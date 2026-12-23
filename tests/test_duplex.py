"""Pipe transport tests on any platform, plus real Linux process tests."""

from contextlib import ExitStack
from io import BytesIO
import os
from pathlib import Path
import selectors
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import duplex


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.selector = self.stack.enter_context(selectors.DefaultSelector())

    def endpoint(self, mode):
        # On Windows select() can watch sockets but not anonymous pipes.
        outside, inside = socket.socketpair()
        self.stack.enter_context(outside)
        outside.settimeout(1)
        with inside:
            inside.setblocking(False)
            stream = self.stack.enter_context(inside.makefile(mode, buffering=0))
        return outside, stream

    def drain(self):
        deadline = time.monotonic() + 2
        while self.selector.get_map():
            self.assertLess(time.monotonic(), deadline)
            duplex._transfer(self.selector, 0.02)

    def test_two_directions_partial_writes_and_eof(self):
        pairs = []
        for data in (b"? 9\x00", b"7\n"):
            sender, source = self.endpoint("rb")
            receiver, dest = self.endpoint("wb")
            log = BytesIO()
            original = dest.write
            dest.write = lambda chunk, write=original: write(chunk[:1])
            channel = duplex._Channel(self.selector, source, dest, log, len(data))
            sender.sendall(data)
            sender.shutdown(socket.SHUT_WR)
            pairs.append((data, receiver, log, channel))
        self.drain()
        for data, receiver, log, channel in pairs:
            self.assertEqual(log.getvalue(), data)
            self.assertFalse(channel.overflow)
            with receiver.makefile("rb") as stream:
                self.assertEqual(stream.read(), data)

    def test_broken_pipe_keeps_local_log(self):
        sender, source = self.endpoint("rb")
        _, dest = self.endpoint("wb")
        log = BytesIO()
        channel = duplex._Channel(self.selector, source, dest, log, 16)
        sender.sendall(b"x")
        with patch.object(dest, "write", side_effect=BrokenPipeError):
            for _ in range(10):
                duplex._transfer(self.selector, 0.02)
                if dest.closed:
                    break
        self.assertTrue(dest.closed)
        sender.sendall(b"y")
        sender.shutdown(socket.SHUT_WR)
        self.drain()
        self.assertEqual(log.getvalue(), b"xy")
        self.assertFalse(channel.overflow)

    def test_logs_and_discarded_streams_both_have_caps(self):
        for log in (BytesIO(), None):
            sender, source = self.endpoint("rb")
            channel = duplex._Channel(self.selector, source, None, log, 3)
            sender.sendall(b"abcd")
            self.drain()
            self.assertTrue(channel.overflow)
            if log is not None:
                self.assertEqual(log.getvalue(), b"abc")

    def test_early_verdict_and_launcher_failure(self):
        def child(code, killed=False, peak=20):
            return SimpleNamespace(proc=SimpleNamespace(returncode=code), killed=killed,
                                   meter=SimpleNamespace(error=None, peak=peak),
                                   boxed=False, over_limit=lambda: None)

        streams = [SimpleNamespace(overflow=False)] * 4
        aborted = child(-9, True, None)
        for peer, expected in ((child(1), "WA"), (child(2), "WA"), (child(3), "ERROR"),
                               (child(1, peak=None), "ERROR")):
            result = duplex._verdict(aborted, peer, streams, b"", None)
            self.assertEqual(result[0], expected)
        with patch.object(duplex, "_exit_result", return_value=("RE", "crash")):
            self.assertEqual(duplex._verdict(child(7), child(1), streams, b"", None)[0], "RE")


@unittest.skipUnless(sys.platform.startswith("linux"), "requires Linux wait4, procfs and prlimit")
class ProcessTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.player, self.peer = root / "player", root / "peer"
        self.player.mkdir()
        self.peer.mkdir()
        self.out, self.err = root / "out", root / "err"

    def interact(self, player, peer, *, seconds=2, output=1, cancel=None):
        def cmd(script):
            return [sys.executable, "-E", "-S", "-c", "import os, sys, time\n" + script]
        return duplex.run_interactive(cmd(player), cmd(peer), self.player, self.peer,
                                      self.out, self.err, seconds, 256, output, cancel=cancel)

    def test_round_trip_private_data_stack_and_trailing_eof(self):
        (self.peer / "input.txt").write_text("12")
        (self.peer / "answer.txt").write_text("23")
        import resource
        hard = resource.getrlimit(resource.RLIMIT_STACK)[1]
        stack = 256 << 20 if hard == resource.RLIM_INFINITY else min(256 << 20, hard)
        player = f"""
import resource
assert not os.path.exists('input.txt')
assert resource.getrlimit(resource.RLIMIT_AS)[0] == 256 << 20
assert resource.getrlimit(resource.RLIMIT_STACK)[0] == {stack}
print('trace', file=sys.stderr)
print('? ' + input(), flush=True)
print('! ' + input(), flush=True)
"""
        peer = """
print('secret', file=sys.stderr)
print(open('input.txt').read(), flush=True)
assert input() == '? 12'
print(open('answer.txt').read(), flush=True)
assert input() == '! 23'
sys.exit(1 if sys.stdin.read().strip() else 0)
"""
        for tail, expected in (("", "AC"), ("print('extra')", "WA")):
            result = self.interact(player + tail, peer)
            self.assertEqual(result["status"], expected, result)
            self.assertIsNotNone(result["memory_kb"])
            self.assertGreaterEqual(result["time_ms"], 0)
            self.assertNotIn("secret", repr(result))
            self.assertEqual(self.err.read_bytes(), b"trace\n")
            self.assertEqual(self.out.read_bytes(), b"? 12\n! 23\n" + (b"extra\n" if tail else b""))

    def test_close_stdout_before_exit(self):
        result = self.interact("os.close(1); assert input() == 'done'",
                               "assert sys.stdin.read() == ''; print('done', flush=True)")
        self.assertEqual(result["status"], "AC", result)

    def test_boxed_interactor_closes_stdout_and_checks_eof(self):
        if not shutil.which("bwrap", path="/usr/bin:/bin"):
            self.skipTest("bubblewrap is not installed")
        from boxed import boxed_argv
        exe = self.player / "probe"
        for name in ("input.txt", "answer.txt"):
            (self.peer / name).write_text("private")
        subprocess.run(["cc", "-x", "c", "-", "-o", str(exe)], check=True, input=b"""
#include <stdio.h>
#include <unistd.h>
int main(void) {
    if (access("input.txt", R_OK) == 0) {
        if (access("answer.txt", R_OK) || getchar() != '!') return 3;
        fclose(stdout);
    } else {
        if (!access("/problem/answer.txt", F_OK)) return 7;
        putchar('!');
        fflush(stdout);
    }
    return getchar() != EOF;
}
""")
        player = boxed_argv([str(exe)], self.player, "run", exe)
        peer = boxed_argv([str(exe)], self.peer, "run", exe, interactor=True)
        probe = subprocess.run(player, input=b"", capture_output=True, timeout=5)
        if probe.returncode and b"namespace" in probe.stderr.lower():
            self.skipTest("bubblewrap cannot create namespaces on this host")
        self.assertEqual(probe.returncode, 0, probe.stderr)
        result = duplex.run_interactive(player, peer, self.player, self.peer,
                                        self.out, self.err, 2, 256, 1)
        self.assertEqual(result["status"], "AC", result)
        self.assertEqual(self.out.read_bytes(), b"!")

    def test_early_rejection_error_and_contestant_crash(self):
        for code, status in ((1, "WA"), (2, "WA"), (3, "ERROR")):
            result = self.interact("time.sleep(30)", f"print('secret', file=sys.stderr); sys.exit({code})")
            self.assertEqual(result["status"], status, result)
            self.assertNotIn("secret", repr(result))
        result = self.interact("sys.exit(7)", "sys.stdin.read(); sys.exit(1)")
        self.assertEqual(result["status"], "RE", result)
        result = self.interact("os.write(2, b'std::bad_alloc'); os.abort()", "sys.stdin.read()")
        self.assertEqual(result["status"], "MLE", result)

    def test_output_limits_and_backpressure(self):
        for fd in (1, 2):
            flood = f"os.write({fd}, b'x' * 8192)"
            read = "sys.stdin.read()"
            result = self.interact(flood, read, output=1 / 1024)
            self.assertEqual(result["status"], "OLE", result)
            self.assertEqual((self.out if fd == 1 else self.err).stat().st_size, 1024)
            result = self.interact(read, flood, output=1 / 1024)
            self.assertEqual(result["status"], "ERROR", result)
        result = self.interact("sys.stdout.buffer.write(b'x' * 1048576)",
                               "assert sys.stdin.buffer.read() == b'x' * 1048576")
        self.assertEqual(result["status"], "AC", result)

    def test_timeout_and_live_cancellation(self):
        for player in ("print('query'); sys.stdin.readline()", "while True: pass"):
            result = self.interact(player, "sys.stdin.readline()", seconds=0.15)
            self.assertEqual(result["status"], "TLE", result)
        cancel = threading.Event()
        timer = threading.Timer(0.15, cancel.set)
        timer.start()
        try:
            result = self.interact("time.sleep(30)", "time.sleep(30)", cancel=cancel)
            self.assertEqual(result["status"], "CANCELLED", result)
        finally:
            timer.cancel()
            timer.join()

    def test_second_spawn_failure_reaps_first_child(self):
        original = subprocess.Popen
        children = []

        def spawn(*args, **kwargs):
            if children:
                raise OSError("second process failed")
            children.append(original(*args, **kwargs))
            return children[0]

        # Build the native helper before intercepting Popen.
        import linuxrunner
        linuxrunner._meter_binary()
        with patch.object(subprocess, "Popen", side_effect=spawn):
            result = self.interact("time.sleep(30)", "time.sleep(30)")
        self.assertEqual(result["status"], "ERROR", result)
        self.assertIsNotNone(children[0].returncode)
        with self.assertRaises(ChildProcessError):
            os.waitpid(children[0].pid, os.WNOHANG)


if __name__ == "__main__":
    unittest.main()
