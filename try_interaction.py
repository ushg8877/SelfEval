#!/usr/bin/env python3
"""本地交互测试：python3 test.py 选手程序 交互库 输入文件 答案文件"""
import argparse
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading


def executable(name):
    path = Path(name).resolve()
    if os.name == "nt" and not path.is_file():
        path = Path(str(path) + ".exe")
    if not path.is_file():
        raise FileNotFoundError(path)
    return str(path)


def forward(src, dst, label):
    # 两个方向各有一个线程。二进制转发，保留原来的换行和结尾。
    try:
        with src, dst:
            while True:
                data = src.read1(4096)
                if not data:
                    break
                for line in data.splitlines():
                    print(label + " > " + line.decode("ascii", errors="backslashreplace"),
                          flush=True)
                dst.write(data)
                dst.flush()
    except (BrokenPipeError, OSError):
        pass  # 对端已提前退出。
    # 输出一端已退出或关闭 stdout，关闭对端 stdin 使它读到 EOF。


def test(args, directory):
    shutil.copyfile(args.input, directory / "input.txt")
    shutil.copyfile(args.answer, directory / "answer.txt")
    player, judge = executable(args.player), executable(args.interactor)
    processes = []
    threads = []
    try:
        program = subprocess.Popen([player], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        processes.append(program)
        library = subprocess.Popen([judge], cwd=directory,
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        processes.append(library)
        for src, dst, label in [(program, library, "player"), (library, program, "judge")]:
            thread = threading.Thread(target=forward, args=(src.stdout, dst.stdin, label))
            thread.start()
            threads.append(thread)
        code = library.wait(timeout=10)
        if code in (1, 2):
            print("Wrong Answer")
            return 1
        if code:
            print("Interactor error (exit code {})".format(code))
            return 3
        code = program.wait(timeout=2)
        if code:
            print("Runtime error (exit code {})".format(code))
            return 1
        print("Accepted")
        return 0
    except subprocess.TimeoutExpired:
        print("Timeout. Check the order of reads and writes, and flush after each line.")
        return 1
    finally:
        for p in processes:
            if p.poll() is None:
                p.kill()
            p.wait()
        for thread in threads:
            thread.join()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("player", "interactor", "input", "answer"):
        parser.add_argument(arg)
    args = parser.parse_args()
    try:
        # 在 Windows 上让 Python 和本机程序使用同一工作目录下的临时文件。
        base = Path.cwd() if os.name == "nt" else None
        with tempfile.TemporaryDirectory(dir=base) as tmp:
            return test(args, Path(tmp))
    except OSError as err:
        print("Local test error:", err)
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
