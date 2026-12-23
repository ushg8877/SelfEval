"""Compile reviewed function-task libraries and read the Color grader report.

The Package loader authenticates the allowed library sources. No checker
program from the ZIP is executed by the judge.
"""
from math import isqrt
from pathlib import Path
import re
import shutil

from packages import FILE_BASE, PackageError, _words


COLOR_POINTS = (3, 3, 94)
COLOR_CAPS = (300, 2, 15000)


def grader_filenames(function, official):
    if not isinstance(function, str) or not FILE_BASE.fullmatch(function):
        raise PackageError("不支持此函数题接口。")
    files = ("grader.cpp", function + ".h")
    if function == "gift" and official:
        files += ("gift_hash.h",)
    return files


def prepare_sources(pkg, source, directory, official):
    """Use a fresh directory so adjacent contestant files cannot shadow the library."""
    directory = Path(directory)
    directory.mkdir()
    files = grader_filenames(pkg.function, official)
    src = directory / "main.cpp"
    shutil.copyfile(source, src)
    prefix = pkg._prefix + ("official/" if official else "public/")
    for filename in files:
        try:
            data = pkg.archive.read(prefix + filename)
        except KeyError as exc:
            raise PackageError("缺少函数题评测库文件 " + filename) from exc
        (directory / filename).write_bytes(data)
    return src


def color_sample_feedback(diagnostic):
    """Report public grader counts as a hint only. Formal scores never use stderr."""
    counts = re.findall(r"^case [1-5]: ([0-9]{1,5}) queries$", diagnostic, re.MULTILINE)
    if not 1 <= len(counts) <= 5:
        return {}
    k = max(map(int, counts))
    return dict(queries=k, message="各组询问次数为 " + "、".join(counts) + f"，最大值为 {k}。")


def grade_color(input_path, output_path, number):
    """Equivalent of the official NOI checker on a numbered Color test."""
    if not 1 <= number <= len(COLOR_POINTS):
        raise PackageError("彩线的正式测试点编号无效。")
    maximum = COLOR_POINTS[number - 1]
    cap = COLOR_CAPS[number - 1]
    with Path(input_path).open("rb") as stream:
        fields = _words(stream)
        cid, t = next(fields, None), next(fields, None)
    if cid != str(number).encode("ascii") or t not in (b"1", b"2", b"3", b"4", b"5"):
        return dict(status="ERROR", score=0, max_score=maximum, message="彩线的正式数据头无效。")
    invalid = dict(status="WA", score=0, max_score=maximum, message="交互报告不完整或询问次数不合法。")
    k = 0
    with Path(output_path).open("rb") as stream:
        report = _words(stream)
        for _ in range(int(t)):
            if next(report, None) != b"Accepted":
                return invalid
            field = next(report, b"")
            if not re.fullmatch(rb"[+-]?[0-9]{1,10}", field):
                return invalid
            count = int(field)
            if not 0 <= count <= cap:
                return invalid
            k = max(k, count)
        if next(report, None) is not None:
            return invalid
    # Integer arithmetic matches the checker's inequality, including square boundaries.
    points = maximum if number < 3 or k <= 302 else isqrt(94 * 94 * 302 // k)
    return dict(status="AC" if points == maximum else "PARTIAL", score=points,
                max_score=maximum, queries=k, message=f"最大询问次数 {k}，得分 {points}/{maximum}。")
