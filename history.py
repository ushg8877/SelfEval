"""Contest catalog and post-contest progress in the candidate's local state."""
from contextlib import closing
import json
import math
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from zipfile import BadZipFile

from candidate import (contest_clock, _remember, _state_dir, _state_root, contest_ended,
                       last_gui_session, saved_gui_session)
from final_round import ioi_score_history, snapshot_ready, snapshot_results


def _legacy_oi_submissions(exam):
    # All rows of an old GUI batch share one HH:MM:SS. Two submissions in
    # the same second are distinguishable only if they repeat a problem.
    session = saved_gui_session(exam) or {}
    records = session.get("records", [])
    counts = {}
    for row in records if isinstance(records, list) else ():
        if not isinstance(row, dict) or row.get("mode") != "samples":
            continue
        pid, stamp = row.get("pid"), row.get("time")
        if pid not in exam.ids or not isinstance(stamp, str) or not stamp:
            continue
        problems = counts.setdefault(stamp, {})
        problems[pid] = problems.get(pid, 0) + 1
    return sum(max(problems.values()) for problems in counts.values())


def _oi_submissions(exam, *, reserve):
    if exam.style != "oi":
        raise ValueError("只有 OI 比赛使用赛中提交次数。")
    try:
        state = _state_dir(exam)
        state.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(state / "practice.sqlite3")) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("CREATE TABLE IF NOT EXISTS oi_submissions "
                       "(id INTEGER PRIMARY KEY CHECK(id=1), used INTEGER NOT NULL CHECK(used>=0))")
            row = db.execute("SELECT used FROM oi_submissions WHERE id=1").fetchone()
            if row is None:
                used = _legacy_oi_submissions(exam)
                db.execute("INSERT INTO oi_submissions VALUES (1, ?)", (used,))
            else:
                used = row[0]
            if reserve and used < exam.oi_submission_limit:
                db.execute("UPDATE oi_submissions SET used=used+1 WHERE id=1")
                return used + 1
    except (OSError, sqlite3.Error) as error:
        raise ValueError(f"无法读写 OI 提交次数：{error}") from error
    if reserve:
        raise ValueError(f"赛中统一提交次数已达上限（{exam.oi_submission_limit} 次）。")
    return used


def oi_submission_count(exam):
    """Number of accepted in-contest batches, shared by all local clients."""
    return _oi_submissions(exam, reserve=False)


def reserve_oi_submission(exam):
    """Charge one validated batch before grading any of its selected problems."""
    return _oi_submissions(exam, reserve=True)


def _record(state, rows):
    state.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(state / "progress.sqlite3")) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS progress (problem TEXT, phase TEXT, passed INTEGER, "
                   "PRIMARY KEY (problem, phase))")
        db.executemany("INSERT INTO progress VALUES (?, ?, ?) ON CONFLICT(problem, phase) "
                       "DO UPDATE SET passed = max(passed, excluded.passed)", rows)


def record_progress(exam, pid, result, upsolve=False):
    if result["status"] in ("ERROR", "CANCELLED"):
        return
    _record(_state_dir(exam), [(pid, "practice" if upsolve else "contest", result["status"] == "AC")])


def _catalog(exam, directory, session):
    state = _state_dir(exam)
    target = state / "catalog.json"
    if (not target.exists() and exam.style == "standard" and session
            and session["fingerprint"] == exam.fingerprint):
        # Older versions retained ICPC verdicts only in the last GUI session.
        rows = [(r["pid"], "contest", True) for r in session.get("records", [])
                if isinstance(r, dict) and r.get("pid") in exam.ids
                and r.get("mode") == "full" and r.get("verdict") == "AC"]
        if rows:
            _record(state, rows)
    _remember(target, dict(title=exam.title, style=exam.style, exam_path=str(exam.path),
                           directory=str(directory), starts_at=exam.starts_at,
                           duration_minutes=exam.duration_minutes,
                           problems=[dict(id=p["id"], points=p["points"]) for p in exam.problems]))


def _migrate_previous(session):
    if not session:
        return
    fingerprint = session["fingerprint"]
    if len(fingerprint) != 64 or any(c not in "0123456789abcdef" for c in fingerprint):
        return
    state = _state_root() / fingerprint
    if (state / "catalog.json").is_file():
        return
    if not (state / "gui-session.json").exists():
        # Save its remaining ICPC verdicts even when this old package has moved.
        _remember(state / "gui-session.json", session)
    from exam import Exam
    try:
        exam = Exam(session["exam_path"])
        if exam.fingerprint == fingerprint:
            _catalog(exam, session["directory"], session)
    except (OSError, BadZipFile, KeyError, ValueError, ImportError):
        # An old package may have been moved. Opening it again restores its path.
        return


def remember_contest(exam, directory):
    session = last_gui_session()
    if session and session["fingerprint"] != exam.fingerprint:
        _migrate_previous(session)
    _catalog(exam, directory, saved_gui_session(exam))


def require_upsolve(exam):
    if not contest_ended(exam):
        raise ValueError("比赛结束后才能补题。")
    if exam.style == "oi" and not snapshot_ready(exam):
        raise ValueError("请先用原选手目录完成 OI 收卷，再提交补题。")


def _summary(path):
    entry = json.loads(path.read_text(encoding="utf-8"))
    exam = SimpleNamespace(**entry, fingerprint=path.parent.name)
    exam.ids = [p["id"] for p in exam.problems]
    clock = contest_clock(exam)
    current = "waiting" if clock.start is None or clock.waiting else ("ended" if clock.ended else "running")
    solved, practice_full, practiced = set(), set(), set()
    dbpath = path.parent / "progress.sqlite3"
    if dbpath.is_file():
        with closing(sqlite3.connect(dbpath)) as db:
            for pid, phase, passed in db.execute("SELECT problem, phase, passed FROM progress"):
                if phase == "practice":
                    practiced.add(pid)
                    if passed:
                        practice_full.add(pid)
                elif passed:
                    solved.add(pid)
    score = None
    final_pending = False
    if exam.style == "ioi":
        scores, best, practiced = ioi_score_history(exam)
        score = math.fsum(scores.values())
        for p in exam.problems:
            pid, maximum = p["id"], p["points"]
            if math.isclose(scores[pid], maximum, rel_tol=1e-12):
                solved.add(pid)
            elif pid in practiced and math.isclose(best[pid], maximum, rel_tol=1e-12):
                practice_full.add(pid)
    elif exam.style == "oi":
        final = snapshot_results(exam)
        if final is not None:
            final_pending = len(final) != len(exam.ids)
            if not final_pending:
                score = math.fsum(result["score"] for result in final.values())
            solved.update(pid for pid, r in final.items() if r["status"] == "AC")
    ids = exam.ids if current != "waiting" or solved or practiced else []
    return dict(fingerprint=exam.fingerprint, title=exam.title, style=exam.style, exam_path=exam.exam_path,
                directory=exam.directory, started_at=clock.start, status=current, problem_ids=ids,
                final_pending=final_pending,
                solved=[pid for pid in ids if pid in solved], practiced=[pid for pid in ids if pid in practiced],
                upsolved=[pid for pid in ids if pid in practice_full - solved], score=score,
                max_score=math.fsum(p["points"] for p in exam.problems))


def list_contests():
    """One entry per contest fingerprint, most recently opened first; works with moved packages."""
    _migrate_previous(last_gui_session())
    entries = []
    state = _state_root()
    if not state.is_dir():
        return []
    for folder in state.iterdir():
        fingerprint = folder.name
        if len(fingerprint) != 64 or any(c not in "0123456789abcdef" for c in fingerprint):
            continue
        path = folder / "catalog.json"
        try:
            if path.is_file():
                entries.append((path.stat().st_mtime_ns, _summary(path)))
            else:
                # Old clients remembered the workspace by fingerprint, but did
                # not always save the package filename, contest title or rules.
                path = folder / "directory.json"
                session = saved_gui_session(SimpleNamespace(fingerprint=fingerprint))
                if path.is_file():
                    directory = json.loads(path.read_text(encoding="utf-8"))
                elif session:
                    directory = session["directory"]
                    path = folder / "gui-session.json"
                else:
                    continue
                title = f"旧比赛 · {Path(directory).name or directory} · {fingerprint[:8]}"
                entry = dict(fingerprint=fingerprint, title=title, style=None,
                             exam_path=session["exam_path"] if session else "", directory=directory,
                             started_at=None, status="unlocated", problem_ids=[], solved=[],
                             upsolved=[], practiced=[], score=None, max_score=None)
                entries.append((path.stat().st_mtime_ns, entry))
        except (OSError, sqlite3.Error, ValueError, KeyError, TypeError):
            # One damaged or concurrently removed local record need not hide the others.
            continue
    return [row for _, row in sorted(entries, key=lambda pair: pair[0], reverse=True)]
