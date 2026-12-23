"""Persist OI final reports and IOI best scores across app sessions."""
from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3
import stat
import tempfile

from candidate import _state_dir, contest_ended


def record_ioi(exam, pid, result, *, upsolve=False):
    if exam.style != "ioi" or pid not in exam.ids:
        raise ValueError("请选择本场 IOI 比赛的有效题号。")
    if result["status"] in ("ERROR", "CANCELLED"):
        return
    parts = result["score_parts"] or {"unscored": 0}
    if any(not isinstance(score, (int, float)) or not math.isfinite(score) or score < 0
           for score in parts.values()):
        raise ValueError("本次提交的计分项无效。")
    state = _state_dir(exam)
    state.mkdir(parents=True, exist_ok=True)
    table = "practice_best" if upsolve else "best"
    with closing(sqlite3.connect(state / "ioi.sqlite3")) as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(f"CREATE TABLE IF NOT EXISTS {table} "
                   "(problem TEXT, part TEXT, score REAL NOT NULL, PRIMARY KEY (problem, part))")
        db.executemany(f"INSERT INTO {table} VALUES (?, ?, ?) ON CONFLICT(problem, part) "
                       f"DO UPDATE SET score = max({table}.score, excluded.score)",
                       ((pid, part, score) for part, score in parts.items()))


def ioi_score_history(exam):
    """Return official totals, totals including practice, and IDs attempted after the contest."""
    parts = {pid: {} for pid in exam.ids}
    maximum = {row["id"]: row["points"] for row in exam.problems}
    def totals():
        return {pid: min(maximum[pid], math.fsum(scores.values())) for pid, scores in parts.items()}
    official = totals()
    practiced = set()
    path = _state_dir(exam) / "ioi.sqlite3"
    if path.is_file():
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("BEGIN")
            tables = {name for name, in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "best" in tables:
                for pid, part, score in db.execute("SELECT problem, part, score FROM best"):
                    parts[pid][part] = score
                official = totals()
            if "practice_best" in tables:
                for pid, part, score in db.execute("SELECT problem, part, score FROM practice_best"):
                    practiced.add(pid)
                    parts[pid][part] = max(parts[pid].get(part, 0), score)
    return official, totals(), practiced


def ioi_scores(exam, *, include_upsolve=False):
    official, combined, _ = ioi_score_history(exam)
    return combined if include_upsolve else official


def _results(db):
    return {pid: json.loads(result) for pid, result in db.execute(
        "SELECT problem, result FROM answers WHERE result IS NOT NULL")}


def _frozen_results(db, ids):
    """None means collection is incomplete. An empty dict can be a valid snapshot."""
    # Missing answers are themselves frozen decisions. Check identities, not
    # just a row count, without reading the source blobs into Python.
    seen, reports = set(), {}
    for pid, kind, size, raw in db.execute(
            "SELECT problem, typeof(source), length(source), result FROM answers"):
        if pid in seen:
            return None
        seen.add(pid)
        report = json.loads(raw) if raw is not None else None
        if kind == "null":
            if not isinstance(report, dict) or report.get("status") != "MISSING":
                return None
        elif kind != "blob" or not 0 < size <= 1024 * 1024:
            return None
        if report is not None:
            reports[pid] = report
    return reports if seen and seen == set(ids) else None


def snapshot_results(exam):
    """Committed OI reports, including partial progress while grading is pending."""
    path = _state_dir(exam) / "final.sqlite3"
    if exam.style != "oi" or not path.is_file():
        return None
    with closing(sqlite3.connect(path)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'answers'").fetchone():
            return None
        return _frozen_results(db, exam.ids)


def snapshot_ready(exam):
    """All official sources (or explicit absences) are frozen, even on a judge error."""
    try:
        return snapshot_results(exam) is not None
    except (OSError, sqlite3.Error, ValueError, TypeError):
        return False


def saved_final(exam):
    results = snapshot_results(exam)
    return results if results is not None and len(results) == len(exam.ids) else None


def _snapshot(ws, row):
    pid = row["id"]
    # The original competition can be reopened against a different directory.
    # Read the chosen tree exactly once, including which answers were missing.
    try:
        source = ws.source_path(pid)
        if not stat.S_ISREG(source.lstat().st_mode):
            raise ValueError("代码路径不是普通文件。")
        with source.open("rb") as stream:
            payload = stream.read(1024 * 1024 + 1)
        if len(payload) > 1024 * 1024:
            raise ValueError("代码超过 1 MiB。")
        if not payload.strip():
            raise ValueError("代码文件为空。")
        return pid, payload, None
    except FileNotFoundError:
        reason = "未找到代码文件。"
    except ValueError as exc:
        reason = str(exc)
    return pid, None, json.dumps(dict(status="MISSING", summary=reason, score=0,
                                       max_score=row["points"]), ensure_ascii=False)


def grade_final(workspace, judge):
    exam = workspace.exam
    if exam.style != "oi" or not contest_ended(exam):
        raise ValueError("OI 比赛结束后才能评定最终成绩。")
    state = workspace.state
    state.mkdir(parents=True, exist_ok=True)
    # The first transaction publishes an entire immutable set of answers. The
    # second serializes grading, while other readers may still inspect the db.
    with closing(sqlite3.connect(state / "final.sqlite3", timeout=86400)) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS answers "
                       "(problem TEXT PRIMARY KEY, source BLOB, result TEXT)")
            if not db.execute("SELECT 1 FROM answers LIMIT 1").fetchone():
                db.executemany("INSERT INTO answers VALUES (?, ?, ?)",
                               (_snapshot(workspace, row) for row in exam.problems))
            elif _frozen_results(db, exam.ids) is None:
                raise ValueError("正式收卷记录不完整，无法重试总评。请检查本场比赛的本地记录。")
        error = None
        with db:
            db.execute("BEGIN IMMEDIATE")
            if not db.execute("SELECT 1 FROM answers WHERE result IS NULL LIMIT 1").fetchone():
                return _results(db)
            with tempfile.TemporaryDirectory(prefix="selfeval-final-") as scratch:
                sources = {}
                for pid, payload in db.execute("SELECT problem, source FROM answers WHERE result IS NULL"):
                    folder = Path(scratch) / pid
                    folder.mkdir()
                    target = folder / (exam.basenames.get(pid, pid) + ".cpp")
                    target.write_bytes(payload)
                    sources[pid] = target
                graded = judge(exam, sources)
                for pid in sources:
                    verdict = graded.get(pid) or {}
                    score = verdict.get("score")
                    if (verdict.get("status") in ("ERROR", "CANCELLED")
                            or not isinstance(score, (float, int)) or not math.isfinite(score)):
                        error = verdict.get("summary") or "终场评测未完成，请重试。"
                        continue
                    report = {key: verdict.get(key) for key in ("status", "summary", "score", "max_score")}
                    # Preserve numeric case feedback for scored reports. Do not
                    # include private diagnostics, reference answers or stderr.
                    fields = ("number", "status", "score", "max_score", "queries", "time_ms", "memory_kb")
                    scored = [{k: v[k] for k in fields if k in v}
                              for v in verdict.get("cases", ()) if "max_score" in v]
                    if scored:
                        report["cases"] = scored
                    db.execute("UPDATE answers SET result = ? WHERE problem = ?",
                               (json.dumps(report, ensure_ascii=False), pid))
        if error:
            raise ValueError(error)
        return _results(db)
