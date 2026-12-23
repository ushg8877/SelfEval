"""Two separately metered Linux processes connected by bounded stdio pipes."""

from array import array
from contextlib import ExitStack
import math
import os
from pathlib import Path
import selectors
import signal
import socket
import subprocess
import sys
import time

from linuxrunner import _Meter, _exit_result, _kill_group, _limited_command, _tree_usage


def _private_stdio(stack, receiver):
    # bwrap's supervisors keep inherited stdio open. Queue only the child
    # ends of these anonymous pipes on the meter's private datagram socket.
    # No supervisor ever holds a duplicate that could delay EOF or EPIPE.
    read_in, write_in = os.pipe()
    with os.fdopen(read_in, "rb", buffering=0):
        stdin = stack.enter_context(os.fdopen(write_in, "wb", buffering=0))
        read_out, write_out = os.pipe()
        with os.fdopen(write_out, "wb", buffering=0):
            stdout = stack.enter_context(os.fdopen(read_out, "rb", buffering=0))
            rights = array("i", [read_in, write_out])
            receiver.sendmsg([b"P"], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, rights)])
    return stdin, stdout


class _Child:
    def __init__(self, stack, argv, cwd, seconds, memory, cap):
        if not sys.platform.startswith("linux"):
            raise RuntimeError("请在 Linux 上运行交互评测。")
        self.boxed = Path(argv[0]).name == "bwrap"
        self.seconds = seconds
        self.memory = memory
        self.cpu = self.rss_kb = 0
        self.killed = False
        self.ticks = os.sysconf("SC_CLK_TCK")
        self.page_kb = os.sysconf("SC_PAGE_SIZE") // 1024
        sender, receiver = socket.socketpair(socket.AF_UNIX, socket.SOCK_DGRAM)
        stack.enter_context(receiver)
        with sender:
            self.meter = _Meter(argv, self.boxed, sender, receiver, private_stdio=self.boxed)
            command, env = _limited_command(self.meter, self.boxed, seconds, memory, cap, True)
            stdio = subprocess.PIPE
            if self.boxed:
                pipes = _private_stdio(stack, receiver)
                stdio = subprocess.DEVNULL
            self.proc = subprocess.Popen(
                command, cwd=cwd, env=env, start_new_session=True, close_fds=True,
                restore_signals=True, pass_fds=(sender.fileno(),), bufsize=0,
                stdin=stdio, stdout=stdio, stderr=subprocess.PIPE)
        if self.boxed:
            self.proc.stdin, self.proc.stdout = pipes
        else:
            stack.enter_context(self.proc.stdin)
            stack.enter_context(self.proc.stdout)
        stack.enter_context(self.proc.stderr)
        # Also runs on partial startup, e.g. when the second Popen fails.
        stack.callback(self.stop)
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            os.set_blocking(stream.fileno(), False)

    def sample(self):
        if self.proc.returncode is not None:
            return
        # Keep the leader's PID allocated until the entire group is stopped.
        flags = os.WEXITED | os.WNOHANG | os.WNOWAIT
        if os.waitid(os.P_PID, self.proc.pid, flags) is not None:
            self.stop(exited=True)
            return
        self.meter.receive()
        if self.meter.pid:
            cpu, pages = _tree_usage(self.meter.pid, self.ticks)
            self.cpu = max(self.cpu, cpu)
            self.rss_kb = max(self.rss_kb, pages * self.page_kb)

    def stop(self, exited=False):
        if self.proc.returncode is not None:
            return
        _kill_group(self.proc.pid)
        _, status, usage = os.wait4(self.proc.pid, 0)
        self.proc.returncode = os.WEXITSTATUS(status) if os.WIFEXITED(status) else -os.WTERMSIG(status)
        self.killed = not exited and self.proc.returncode == -signal.SIGKILL
        self.cpu = max(self.cpu, usage.ru_utime + usage.ru_stime)
        self.meter.receive()
        if self.meter.peak is not None:
            self.rss_kb = max(self.rss_kb, self.meter.peak)

    def over_limit(self):
        if self.cpu > self.seconds:
            return "TLE", "CPU 时间超过限制"
        if self.rss_kb * 1024 > self.memory:
            return "MLE", "观测到常驻内存超过限制"


class _Channel:
    """One way only. Pause reads while a partial write is pending."""

    def __init__(self, selector, source, dest, log, cap):
        self.selector = selector
        self.source = source
        self.dest = dest
        self.log = log
        self.remaining = cap
        self.pending = None
        self.overflow = False
        selector.register(source, selectors.EVENT_READ, self)

    def transfer(self):
        if self.pending is not None:
            dest = self.dest
            try:
                sent = dest.write(self.pending)
                if sent is None:
                    return
                self.pending = self.pending[sent:]
                if self.pending:
                    return
            except BrokenPipeError:
                # The reader is gone. Keep draining and counting the writer's
                # output without turning the reader's verdict into SIGPIPE.
                self.dest = None
            self.selector.unregister(dest)
            if self.dest is None:
                dest.close()
            self.pending = None
            self.selector.register(self.source, selectors.EVENT_READ, self)
            return

        data = self.source.read(64 * 1024)
        if data is None:
            return
        if len(data) > self.remaining:
            self.overflow = True
            data = data[:self.remaining]
        self.remaining -= len(data)
        if self.log is not None:
            self.log.write(data)
        if not data or self.overflow:
            self.selector.unregister(self.source)
            self.source.close()
            if self.dest is not None:
                self.dest.close()
        elif self.dest is not None:
            self.pending = memoryview(data)
            self.selector.unregister(self.source)
            self.selector.register(self.dest, selectors.EVENT_WRITE, self)


def _transfer(selector, timeout):
    for key, _ in selector.select(timeout):
        key.data.transfer()


def _verdict(player, peer, streams, diagnostic, interrupted):
    if interrupted == "CANCELLED":
        return "CANCELLED", "评测已停止。"
    out, err, peer_out, peer_err = streams
    if out.overflow or err.overflow:
        return "OLE", "输出超过大小限制"
    exceeded = player.over_limit()
    if exceeded:
        return exceeded
    if not player.killed:
        if player.meter.error:
            return "ERROR", "资源计量器无法启动测试程序。"
        status, message = _exit_result(player.proc.returncode, diagnostic, player.boxed)
        if status == "ERROR":
            return "ERROR", "无法启动测试程序。"
        if status != "OK":
            return status, message
        if player.meter.peak is None:
            return "ERROR", "未收到测试程序的内存计量结果。"
    if peer_out.overflow or peer_err.overflow or peer.over_limit():
        return "ERROR", "交互程序超过资源限制。"
    if not peer.killed:
        # A launcher (e.g. bwrap) can itself exit with code 1. Only accept
        # verdicts if the meter confirmed that the interactor actually ran.
        if peer.meter.error or peer.meter.peak is None:
            return "ERROR", "未收到交互程序的计量结果。"
        if peer.proc.returncode in (1, 2):
            return "WA", "交互程序判定答案或交互格式错误。"
        if peer.proc.returncode:
            return "ERROR", "交互程序异常退出。"
    if interrupted == "TLE":
        return "TLE", "交互等待超时，请检查交互流程和输出刷新。"
    if player.killed or peer.killed:
        return "ERROR", "交互意外中断。"
    return "AC", ""


def _run(argv, peer_argv, cwd, peer_cwd, stdout_path, stderr_path,
         time_limit, memory_mb, output_mb, cancel):
    if not argv or not peer_argv or not all(math.isfinite(v) and v > 0
                                            for v in (time_limit, memory_mb, output_mb)):
        raise ValueError("程序与资源限制无效")
    memory, cap = (int(v * 1024 * 1024) for v in (memory_mb, output_mb))
    with ExitStack() as stack:
        out = stack.enter_context(open(stdout_path, "wb"))
        err = stack.enter_context(open(stderr_path, "w+b"))
        if cancel is not None and cancel.is_set():
            return dict(status="CANCELLED", time_ms=0, memory_kb=None, message="评测已停止。")
        peer = _Child(stack, peer_argv, peer_cwd, max(5, time_limit * 2), max(512 << 20, memory), cap)
        player = _Child(stack, argv, cwd, time_limit, memory, cap)
        selector = stack.enter_context(selectors.DefaultSelector())
        a, b = player.proc, peer.proc
        streams = (_Channel(selector, a.stdout, b.stdin, out, cap),
                   _Channel(selector, a.stderr, None, err, cap),
                   _Channel(selector, b.stdout, a.stdin, None, cap),
                   _Channel(selector, b.stderr, None, None, cap))
        interrupted = None
        deadline = time.monotonic() + 3 * time_limit + 1
        next_sample = 0
        while True:
            now = time.monotonic()
            if cancel is not None and cancel.is_set():
                interrupted = "CANCELLED"
                break
            if now >= next_sample:
                player.sample()
                peer.sample()
                if (player.over_limit() or peer.over_limit() or a.returncode or b.returncode
                        or (a.returncode is not None and b.returncode is not None)):
                    break
                next_sample = now + 0.01
            if any(s.overflow for s in streams):
                break
            if now >= deadline:
                interrupted = "TLE"
                break
            _transfer(selector, max(0, min(next_sample, deadline) - time.monotonic()))
        player.stop()
        peer.stop()
        # Preserve output still in the kernel pipes, even after process exit.
        deadline = time.monotonic() + 1
        while selector.get_map() and time.monotonic() < deadline:
            _transfer(selector, 0.01)
        err.seek(0)
        status, message = _verdict(player, peer, streams, err.read(2048), interrupted)
        measured = player.rss_kb if player.meter.peak is not None or player.rss_kb else None
        return dict(status=status, time_ms=round(player.cpu * 1000, 2),
                    memory_kb=measured, message=message)


def run_interactive(argv, peer_argv, cwd, peer_cwd, stdout_path, stderr_path,
                    time_limit, memory_mb, output_mb, *, cancel=None):
    """Run a contestant and a trusted interactor; report only contestant usage."""
    try:
        return _run(argv, peer_argv, cwd, peer_cwd, stdout_path, stderr_path,
                    time_limit, memory_mb, output_mb, cancel)
    except (OSError, RuntimeError, ValueError, OverflowError) as exc:
        message = exc.strerror if isinstance(exc, OSError) else str(exc)
        return dict(status="ERROR", time_ms=0, memory_kb=None, message=message or "交互评测失败。")
