"""Remember the directory chosen at open and prepare materials at contest start."""
import errno
from contextlib import closing
from datetime import datetime
from io import BytesIO
import json
import math
import os
import sqlite3
from pathlib import Path
import stat
import time
from tempfile import NamedTemporaryFile
from typing import NamedTuple, Optional
from zipfile import ZipFile


def _state_root():
    xdg = Path(os.environ.get("XDG_STATE_HOME", ""))
    base = xdg if xdg.is_absolute() else Path.home() / ".local" / "state"
    return base / "selfeval"


def _state_dir(exam):
    return _state_root() / exam.fingerprint


def _remember(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        stage = Path(f.name)
    try:
        stage.write_text(json.dumps(value, ensure_ascii=True), encoding="utf-8")
        stage.replace(path)
    finally:
        stage.unlink(missing_ok=True)


def _recall(path):
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return Path(value) if isinstance(value, str) and value else None
    except (FileNotFoundError, ValueError):
        return None


def last_gui_session():
    try:
        value = json.loads((_state_root() / "last-session.json").read_text(encoding="utf-8"))
        if isinstance(value, dict) and all(isinstance(value.get(key), str) for key in
                                           ("exam_path", "fingerprint", "directory")):
            return value
    except (OSError, ValueError):
        pass
    return None


def remember_gui_session(exam, workspace, entered, pid, view, **feedback):
    session = dict(exam_path=str(exam.path), fingerprint=exam.fingerprint, directory=str(workspace.root),
                   entered=entered, deadline=workspace.deadline, pid=pid, view=view, **feedback)
    _remember(_state_dir(exam) / "gui-session.json", session)
    _remember(_state_root() / "last-session.json", session)


def saved_gui_session(exam):
    try:
        session = json.loads((_state_dir(exam) / "gui-session.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        session = last_gui_session()
    if (isinstance(session, dict) and session.get("fingerprint") == exam.fingerprint
            and isinstance(session.get("directory"), str)):
        return session
    return None


def remember_home():
    session = last_gui_session()
    if session:
        _remember(_state_root() / "last-session.json", dict(session, home=True))


def last_workspace():
    state = _state_root()
    latest = state / "last-directory.json"
    if latest.exists():
        return _saved_directory(latest)
    # Older clients recorded each selection under its contest fingerprint.
    records = (path for path in state.glob("*/directory.json") if len(path.parent.name) == 64)
    for record in sorted(records, key=lambda path: path.stat().st_mtime_ns, reverse=True):
        saved = _saved_directory(record)
        if saved:
            return saved
    return None


def _saved_directory(record):
    saved = _recall(record)
    return saved if saved and saved.is_absolute() and saved.is_dir() else None


def legacy_gui_session(exam, directory):
    # Older releases saved a clock and workspace for each fingerprint, but no package path.
    records = [entry for entry in _state_root().glob("*/directory.json")
               if len(entry.parent.name) == 64 and all(c in "0123456789abcdef" for c in entry.parent.name)]
    if records != [_state_dir(exam) / "directory.json"] or _saved_directory(records[0]) != directory:
        return None
    clock = contest_clock(exam)
    return dict(exam_path=str(exam.path), fingerprint=exam.fingerprint, directory=str(directory),
                entered=clock.start is not None and not clock.waiting, deadline=clock.deadline)


def _saved_start(exam):
    try:
        value = float((_state_dir(exam) / "started-at.json").read_text(encoding="ascii"))
        return value if math.isfinite(value) and value > 0 else None
    except (FileNotFoundError, ValueError):
        return None


class ContestClock(NamedTuple):
    start: Optional[float]
    scheduled: bool
    now: float
    deadline: Optional[float]
    ended: bool

    @property
    def waiting(self):
        return self.scheduled and self.start is not None and self.now < self.start


def _boot_time():
    """Linux elapsed time shared by all processes, including time suspended."""
    try:
        boot = Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        return boot, time.clock_gettime(time.CLOCK_BOOTTIME)
    except (AttributeError, OSError, ValueError):
        return None, None


def _read_local(exam, db):
    if db is not None and db.execute("SELECT 1 FROM sqlite_master WHERE name='clock'").fetchone():
        db.row_factory = sqlite3.Row
        row = db.execute("SELECT * FROM clock WHERE id=1").fetchone()
        if row:
            return dict(row)
    return {"started": _saved_start(exam)}


def _save_local(db, start, scheduled, boot=None, baseline=None):
    db.execute("CREATE TABLE IF NOT EXISTS clock(id INTEGER PRIMARY KEY, started REAL NOT NULL)")
    columns = {r[1] for r in db.execute("PRAGMA table_info(clock)")}
    for key, spec in (("scheduled", "INTEGER NOT NULL DEFAULT 0"), ("boot_id", "TEXT"), ("boot_start", "REAL")):
        if key not in columns:
            db.execute(f"ALTER TABLE clock ADD COLUMN {key} {spec}")
    db.execute("INSERT OR REPLACE INTO clock(id,started,scheduled,boot_id,boot_start) VALUES(1,?,?,?,?)",
               (start, scheduled, boot, baseline))


def _reading(exam, start, scheduled, now):
    deadline = None
    ended = False
    if start is not None:
        if exam.duration_minutes is not None:
            deadline = start + exam.duration_minutes * 60
            ended = now >= deadline
        else:
            ended = (_state_dir(exam) / "ended-at.json").is_file()
    return ContestClock(start, scheduled, now, deadline, ended)


def _local_clock(exam, db, *, resume=False):
    row = _read_local(exam, db)
    start, scheduled = row["started"], bool(row.get("scheduled"))
    now = time.time()
    if start is not None and exam.duration_minutes is not None:
        boot, ticks = _boot_time()
        if boot and boot == row.get("boot_id") and row.get("boot_start") is not None:
            # Express elapsed time in the original start's epoch so submitted_at,
            # the countdown and the official cutoff use exactly the same units.
            now = start + max(0.0, ticks - row["boot_start"])
        elif boot and resume and (not scheduled or now >= start):
            # First opening after an upgrade/reboot, or a local reservation
            # reaching its start. Preserve time already spent away from the app.
            now = max(now, start)
            _save_local(db, start, scheduled, boot, ticks - (now - start))
        # Collection is irreversible. In particular an old client may have
        # collected answers before a user's wall clock was corrected.
        deadline = start + exam.duration_minutes * 60
        if now < deadline and exam.style == "oi" and (_state_dir(exam) / "final.sqlite3").is_file():
            from final_round import snapshot_ready
            if snapshot_ready(exam):
                now = deadline
    return _reading(exam, start, scheduled, now)


def contest_clock(exam, *, resume=False):
    """One coherent reading. Organizer-set contests always follow civil time."""
    if exam.starts_at is not None:
        return _reading(exam, exam.starts_at, True, time.time())
    path = _state_dir(exam) / "practice.sqlite3"
    if not path.is_file() and not (resume and _saved_start(exam) is not None):
        return _local_clock(exam, None)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE" if resume else "BEGIN")
        return _local_clock(exam, db, resume=resume)


def require_contest_started(exam):
    clock = contest_clock(exam)
    if clock.start is None:
        raise ValueError("请先选择选手目录，并点击「开始比赛」。")
    if clock.waiting:
        when = datetime.fromtimestamp(clock.start).astimezone()
        raise ValueError(f"比赛尚未开始，将于本地时间 {when:%Y-%m-%d %H:%M:%S %z} 开赛。")


def contest_ended(exam, now=None):
    """An explicit now represents a submission timestamp from contest_clock."""
    clock = contest_clock(exam)
    return clock.ended if now is None or clock.deadline is None else now >= clock.deadline


def _missing_file(path):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return True
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"这里需要一个普通文件，请检查路径：{path}")
    return False


def _supply(path, contents):
    # Publish a complete file without replacing any existing contestant work.
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        stage = Path(f.name)
    try:
        stage.write_bytes(contents)
        try:
            os.link(stage, path)
        except OSError as exc:
            if exc.errno == errno.EEXIST:
                _missing_file(path)
            elif exc.errno in (errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS):
                # Some removable and shared filesystems do not support hard links.
                try:
                    stream = path.open("xb")
                except FileExistsError:
                    _missing_file(path)
                else:
                    with stream:
                        try:
                            stream.write(contents)
                            stream.flush()
                        except OSError:
                            stream.close()
                            path.unlink(missing_ok=True)
                            raise
            else:
                raise
    finally:
        stage.unlink(missing_ok=True)


def _check_source(path):
    if not path.is_file():
        raise ValueError(f"找不到本题的代码文件：{path}")
    if path.suffix.lower() not in (".cpp", ".cc", ".cxx", ".c++") and path.suffix != ".C":
        raise ValueError(f"请选择 C++ 源文件：{path}")


def validate_selection(exam, ids):
    if not ids:
        raise ValueError("请至少选择一道题。")
    if exam.style != "oi" and len(ids) > 1:
        raise ValueError("ICPC 和 IOI 每次只能提交一道题。")
    for pid in ids:
        if pid not in exam.ids:
            raise ValueError(f"未知题号：{pid}")


_CPP_SUFFIXES = (".cpp", ".cc", ".cxx", ".c++", ".C")


def _title_names(problem):
    names = [problem.get("basename", "")]
    for title in (problem["title"], problem.get("english_title")):
        if title:
            words = title.split()
            names.extend((title.strip(), "_".join(words), "-".join(words), "".join(words)))
    return names


def _icpc_source(directory, stems, exact_id=None):
    # Prefer the exact spelling on case-sensitive filesystems, then a case
    # variant. Compare entries instead of building a path from a contest title.
    entries = {}
    for entry in sorted(directory.iterdir(), key=lambda p: p.name):
        if exact_id and entry.stem.casefold() == exact_id.casefold() and entry.stem != exact_id:
            continue
        if entry.suffix in _CPP_SUFFIXES or entry.suffix.lower() in _CPP_SUFFIXES[:-1]:
            entries.setdefault(entry.name.casefold(), []).append(entry)
    for stem in stems:
        for suffix in _CPP_SUFFIXES:
            name = stem + suffix
            matches = entries.get(name.casefold(), ())
            for path in sorted(matches, key=lambda p: p.name != name):
                if path.is_file():
                    return path
    return None


class CandidateWorkspace:
    def __init__(self, exam, directory):
        self.exam = exam
        self.root = Path(directory).expanduser().resolve(strict=True)
        if not self.root.is_dir():
            raise ValueError(f"请选择一个比赛目录：{self.root}")
        self.state = _state_dir(exam)
        self.ready = False
        self.prepare()
        if self.previous(exam) != self.root:
            _remember(self.state / "directory.json", str(self.root))
        recent = _state_root() / "last-directory.json"
        if _saved_directory(recent) != self.root:
            _remember(recent, str(self.root))
        from history import remember_contest
        remember_contest(exam, self.root)

    @property
    def start_time(self):
        return contest_clock(self.exam).start

    def start(self, *, at=None):
        if self.exam.starts_at is not None:
            if at is not None:
                raise ValueError("本场使用出题方指定的开赛时间。")
            self.exam.require_started()
            return self.prepare()
        self.state.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.state / "practice.sqlite3")) as db, db:
            db.execute("BEGIN IMMEDIATE")
            clock = _local_clock(self.exam, db)
            now = time.time()
            retry = self.exam.style == "standard" and clock.ended
            if at is not None:
                if not math.isfinite(at) or at <= now:
                    raise ValueError("请选择将来的开赛时间。")
                if clock.start is not None and not clock.waiting and not retry:
                    raise ValueError("比赛已经开始，无法修改开赛时间。")
            if clock.start is None or clock.waiting or retry:
                if at is None:
                    _save_local(db, now, False, *_boot_time())
                else:
                    _save_local(db, at, True)
        return self.prepare()

    def prepare(self):
        clock = contest_clock(self.exam, resume=True)
        self.scheduled, self.deadline = clock.scheduled, clock.deadline
        if clock.start is None or clock.waiting:
            self.ready = False
            return False
        if not self.ready and self.exam.style in ("oi", "ioi") and not clock.ended:
            self._prepare_oi()
        self.ready = True
        return True

    def prepare_upsolve(self):
        from history import require_upsolve
        require_upsolve(self.exam)
        # Missing answers must be recorded before creating any blank templates.
        if self.exam.style in ("oi", "ioi"):
            self._prepare_oi()

    def finish(self):
        require_contest_started(self.exam)
        if self.exam.style != "oi" or self.exam.duration_minutes is not None:
            raise ValueError("只有不限时 OI 比赛可以手动交卷。")
        _supply(self.state / "ended-at.json", str(time.time()).encode("ascii"))

    @staticmethod
    def previous(exam):
        return _saved_directory(_state_dir(exam) / "directory.json")

    def _problem_dir(self, pid):
        if pid not in self.exam.ids:
            raise ValueError(f"没有题号 {pid}。")
        name = self.exam.basenames.get(pid, pid)
        folder = self.root / name
        if self.exam.style in ("oi", "ioi") and folder.is_symlink():
            raise ValueError(f"试题目录是符号链接，请换一个目录：{folder}")
        return folder

    def _prepare_oi(self):
        booklet = self.root / "problemset.pdf"
        if _missing_file(booklet):
            _supply(booklet, self.exam.public("booklet.pdf"))
        for row in self.exam.problems:
            pid = row["id"]
            folder = self._problem_dir(pid)
            folder.mkdir(exist_ok=True)
            if row.get("handouts"):
                self._prepare_handouts(row, folder)
                continue
            for suffix in (".pdf", ".cpp"):
                target = folder / (folder.name + suffix)
                if _missing_file(target):
                    _supply(target, self.exam.public(f"pdf/{pid}.pdf") if suffix == ".pdf" else b"")
            # public_samples() stores these under ex_N; the paper cites N.in / N.ans.
            missing = []
            for i in range(1, row["samples"] + 1):
                for suffix in (".in", ".ans"):
                    target = folder / (str(i) + suffix)
                    if _missing_file(target):
                        missing.append(target)
            if missing:
                with ZipFile(BytesIO(self.exam.public(f"samples/{pid}.zip"))) as samples:
                    for target in missing:
                        _supply(target, samples.read("ex_" + target.name))

    def _prepare_handouts(self, row, folder):
        """Install paper-named samples and the reviewed public, never official, grader."""
        from packages import Package
        pid = row["id"]
        def supply(name, value):
            target = folder / name
            if _missing_file(target):
                _supply(target, value())
        supply(folder.name + ".pdf", lambda: self.exam.public(f"pdf/{pid}.pdf"))
        with Package(BytesIO(self.exam.public(f"samples/{pid}.zip"))) as pkg:
            if pkg.n_samples != row["samples"] or (pkg.library and
                    (pkg.has_official or pkg.library != folder.name)):
                raise ValueError("题目附件与试题目录不匹配。")
            if pkg.library:
                for name, data in pkg.public_files.items():
                    supply("使用说明.txt" if name == "readme.txt" else name, lambda: data)
                if pkg.interactor:
                    supply("test.py", Path(__file__).with_name("try_interaction.py").read_bytes)
            else:
                supply(folder.name + ".cpp", bytes)
            for i in range(1, pkg.n_samples + 1):
                for entry, ext in zip(pkg._names(i, True), (".in", ".ans")):
                    supply(f"{pkg.sample_prefix}{i}{ext}", lambda: pkg.archive.read(pkg._prefix + entry))

    def source_path(self, pid):
        folder = self._problem_dir(pid)
        if self.exam.style in ("oi", "ioi"):
            return folder / (folder.name + ".cpp")
        problem = self.exam.problems[self.exam.ids.index(pid)]
        # An alias shared by two tasks must never select the other task's code.
        reserved = {other.casefold() for other in self.exam.ids if other != pid}
        exact_id = pid if pid.casefold() in reserved else None
        for other in self.exam.problems:
            if other["id"] != pid:
                reserved.update(name.casefold() for name in _title_names(other))
        ids = [pid] if exact_id else [pid.lower(), pid]
        names = list(dict.fromkeys(ids + [name for name in _title_names(problem)
                                   if name and name.casefold() not in reserved]))
        found = _icpc_source(self.root, names, exact_id)
        if found:
            return found
        by_name = {}
        for item in sorted(self.root.iterdir(), key=lambda path: path.name):
            by_name.setdefault(item.name.casefold(), []).append(item)
        for name in names:
            for subdir in sorted(by_name.get(name.casefold(), ()), key=lambda p: p.name != name):
                if exact_id and subdir.name.casefold() == pid.casefold() and subdir.name != pid:
                    continue
                if subdir.is_dir():
                    found = _icpc_source(subdir, [subdir.name] + names, exact_id)
                    if found:
                        return found
        return self.root / (ids[0] + ".cpp")

    def submission(self, pid, *, upsolve=False):
        require_contest_started(self.exam)
        if upsolve:
            self.prepare_upsolve()
        elif contest_ended(self.exam):
            if self.exam.style == "standard" and self.exam.starts_at is None:
                raise ValueError("本轮练习已结束，请点击「开始比赛」或使用 --start 开始新一轮。")
            raise ValueError("比赛已结束，已停止接收提交。")
        self.prepare()
        path = self.source_path(pid)
        if self.exam.style in ("oi", "ioi"):
            _missing_file(path)
        _check_source(path)
        if not path.stat().st_size:
            raise ValueError(f"代码文件是空的，请先编写并保存：{path}")
        return path
