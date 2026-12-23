"""Clock, persistence and OI lifecycle regressions, without opening a desktop."""
from contextlib import closing, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from candidate import CandidateWorkspace, contest_clock, contest_ended
from exam import Exam, build_exam, judge_exam
from final_round import grade_final, snapshot_ready, saved_final
from gui import SelfEval
from history import list_contests, oi_submission_count, require_upsolve
import menu
from studio_data import build_data_package


class TestCase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.folder = self.tmp / "player"
        self.folder.mkdir()
        self.wall = 1700000000.
        self.boot, self.ticks = "test-boot", 45.
        self.patch(patch.dict(os.environ, XDG_STATE_HOME=str(self.tmp / "state")))
        self.patch(patch("candidate.time", time=lambda: self.wall))
        self.patch(patch("candidate._boot_time", side_effect=lambda: (self.boot, self.ticks)))

    def patch(self, ctx):
        result = ctx.start()
        self.addCleanup(ctx.stop)
        return result


class ContestClockTests(TestCase):
    def setUp(self):
        super().setUp()
        self.exam = SimpleNamespace(style="standard", fingerprint="d"*64, starts_at=None,
                                    duration_minutes=150, ids=["A"], basenames={},
                                    problems=[{"id": "A", "title": "Hello", "points": 100}],
                                    path=self.tmp / "test.seexam", title="Example")
        self.ws = CandidateWorkspace(self.exam, self.folder)
        (self.folder / "a.cpp").write_bytes(b"int main(){}")

    def test_jumps_reopen_and_next_round(self):
        self.ws.start()
        start = self.wall
        self.ticks += 90
        self.wall += 10800
        other = CandidateWorkspace(self.exam, self.folder)
        self.assertEqual(other.deadline, start + 9000)
        self.assertEqual(contest_clock(self.exam).now, start + 90)
        self.assertFalse(contest_ended(self.exam))
        self.assertEqual(list_contests()[0]["status"], "running")
        other.start()
        self.assertEqual(other.start_time, start)
        self.assertEqual(other.submission("A").name, "a.cpp")
        self.wall -= 21600
        self.ticks += 8909.75
        submitted = contest_clock(self.exam).now
        self.assertFalse(contest_ended(self.exam))
        self.ticks += .25
        self.assertTrue(contest_ended(self.exam))
        self.assertEqual(list_contests()[0]["status"], "ended")
        self.assertFalse(contest_ended(self.exam, now=submitted))
        with self.assertRaisesRegex(ValueError, "已结束"):
            self.ws.submission("A")
        self.ws.start()
        self.assertEqual(contest_clock(self.exam).deadline, self.wall + 9000)
        self.assertFalse(contest_ended(self.exam))

    def test_other_window_reschedules_then_wall_time_changes(self):
        self.ws.start(at=self.wall + 60)
        other = CandidateWorkspace(self.exam, self.folder)
        other.start(at=self.wall + 3660)
        self.wall += 70
        self.assertFalse(self.ws.prepare())
        self.assertTrue(contest_clock(self.exam).waiting)
        self.wall += 3590
        self.ticks += 3660
        self.assertTrue(other.prepare())
        self.wall += 5401
        self.ticks += 5401
        self.assertEqual(self.ws.submission("A").name, "a.cpp")
        self.wall += 7200
        self.assertFalse(contest_ended(self.exam))
        self.wall -= 20000
        self.assertFalse(contest_clock(self.exam).waiting)
        self.ticks += 3599
        self.assertTrue(contest_ended(self.exam))

    def test_stale_window_without_preparing(self):
        self.ws.start(at=self.wall + 60)
        other = CandidateWorkspace(self.exam, self.folder)
        other.start(at=self.wall + 3660)
        self.wall += 9061
        self.ticks += 9061
        self.assertGreaterEqual(self.wall, self.ws.deadline)
        self.assertFalse(contest_ended(self.exam))
        self.assertEqual(self.ws.submission("A").name, "a.cpp")

    def test_old_database_and_boot_change(self):
        with closing(sqlite3.connect(self.ws.state / "practice.sqlite3")) as db, db:
            db.execute("CREATE TABLE clock(id INTEGER PRIMARY KEY, started REAL NOT NULL)")
            db.execute("INSERT INTO clock VALUES(1, ?)", (self.wall - 600,))
        self.ws.prepare()
        deadline = self.wall + 8400
        self.wall += 10800
        self.assertEqual(contest_clock(self.exam).deadline, deadline)
        self.assertFalse(contest_ended(self.exam))
        self.boot, self.ticks = "second-boot", 1.
        self.wall = deadline - 30
        self.ws.prepare()
        self.assertFalse(contest_ended(self.exam))
        self.wall -= 10800
        self.ticks += 30
        self.assertTrue(contest_ended(self.exam))

    def test_no_boot_time_fallback_and_legacy_start(self):
        self.boot, self.ticks = None, None
        (self.ws.state / "started-at.json").write_text(str(self.wall - 8999))
        self.ws.prepare()
        self.assertFalse(contest_ended(self.exam))
        self.wall += 1
        self.assertTrue(contest_ended(self.exam))

    def test_organizer_fixed_dates_are_absolute(self):
        self.exam.starts_at = self.wall + 30
        self.assertFalse(self.ws.prepare())
        self.ticks += 20000
        self.assertTrue(contest_clock(self.exam).waiting)
        self.wall += 30
        self.assertTrue(self.ws.prepare())
        self.wall += 9000
        self.assertTrue(contest_ended(self.exam))


def verdict(score=100):
    return dict(status="AC" if score == 100 else "WA", summary="graded",
                max_score=100, score=score, cases=[dict(number=1, status="AC", memory_kb=1024,
                time_ms=1, stderr="hidden")])


class OiTests(TestCase):
    def setUp(self):
        super().setUp()
        for name in ("tests", "samples"):
            d = self.tmp / name
            d.mkdir()
            (d / "1.in").write_bytes(name.encode())
            (d / "1.ans").write_bytes(b"sample\n")
        (self.tmp / "book.pdf").write_bytes(b"%PDF-1.4\n%%EOF\n")
        build_data_package(self.tmp / "data.zip", self.tmp / "tests", self.tmp / "samples")
        spec = dict(title="Regression", style="oi", duration_minutes=1, pdf="book.pdf",
                    oi_submission_limit=1, problems=[
                        dict(id=p, title=p, basename=p.lower(), pdf="book.pdf", data="data.zip")
                        for p in ("A", "B", "C")])
        (self.tmp / "contest.json").write_text(json.dumps(spec), encoding="utf-8")
        build_exam(self.tmp / "contest.json", self.tmp / "test.seexam")
        self.exam = Exam(self.tmp / "test.seexam")
        self.ws = CandidateWorkspace(self.exam, self.folder)
        self.assertTrue(self.ws.start())
        for pid in ("A", "B"):
            self.ws.source_path(pid).write_bytes(b"original " + pid.encode())

    def test_oi_sample_until_cutoff_then_upsolve(self):
        with self.assertRaisesRegex(ValueError, "结束后"):
            self.ws.prepare_upsolve()
        self.wall += 10800
        self.ticks += 59.75
        self.assertEqual(judge_exam(self.exam.path, "A", self.ws.source_path("A"), "full")["status"], "ERROR")
        self.assertEqual(judge_exam(self.exam.path, "A", self.ws.source_path("A"), "upsolve")["status"], "ERROR")
        with patch("judge.evaluate", return_value=verdict()) as run, redirect_stdout(StringIO()):
            self.assertEqual(menu.submit_questions(self.ws, ["A", "B"]), 0)
            self.assertEqual([c.args[2] for c in run.call_args_list], ["samples", "samples"])
        self.assertEqual(oi_submission_count(self.exam), 1)
        with self.assertRaisesRegex(ValueError, "结束后"):
            grade_final(self.ws, Mock())
        self.ticks += .25
        with self.assertRaisesRegex(ValueError, "已结束"):
            self.ws.submission("A")
        with self.assertRaisesRegex(ValueError, "收卷"):
            require_upsolve(self.exam)
        original = grade_final(self.ws, lambda e, src: {"A": verdict(35), "B": verdict()})
        self.assertEqual(original["C"]["status"], "MISSING")
        self.ws.source_path("A").write_bytes(b"upsolve A")
        self.ws.source_path("C").write_bytes(b"upsolve C")
        with patch("judge.evaluate", return_value=verdict()) as run, redirect_stdout(StringIO()):
            self.assertEqual(menu.main(["--exam", str(self.exam.path), "--upsolve", "A", "C"]), 0)
            self.assertEqual([c.args[2] for c in run.call_args_list], ["full", "full"])
        self.assertEqual(saved_final(self.exam), original)
        self.assertEqual(oi_submission_count(self.exam), 1)
        row = list_contests()[0]
        self.assertEqual((row["score"], row["solved"], row["upsolved"]), (135, ["B"], ["A", "C"]))

    def test_error_practice_fresh_directory_and_preserved_sources(self):
        self.ticks += 60
        with self.assertRaisesRegex(ValueError, "retry"):
            grade_final(self.ws, lambda e, src: {"A": verdict(),
                         "B": dict(status="ERROR", summary="retry")})
        self.assertTrue(snapshot_ready(self.exam))
        self.assertIsNone(saved_final(self.exam))
        self.assertTrue(list_contests()[0]["final_pending"])
        self.ws.source_path("B").write_bytes(b"rewritten B")
        fresh = self.tmp / "practice"
        fresh.mkdir()
        ws = CandidateWorkspace(self.exam, fresh)
        self.assertFalse(ws.source_path("C").exists())
        ws.prepare_upsolve()
        self.assertEqual((fresh / "a/1.in").read_bytes(), b"samples")
        self.assertEqual(ws.source_path("C").read_bytes(), b"")
        ws.source_path("B").write_bytes(b"practice")
        self.assertEqual(ws.submission("B", upsolve=True).read_bytes(), b"practice")
        with patch("exam._official_result", return_value=verdict(70)):
            result = judge_exam(self.exam.path, "B", ws.source_path("B"), "upsolve")
        self.assertEqual(result["score"], 70)
        self.assertNotIn("hidden", str(result))
        def retry(exam, src):
            self.assertEqual(list(src), ["B"])
            self.assertEqual(src["B"].read_bytes(), b"original B")
            return {"B": verdict(20)}
        final = grade_final(ws, retry)
        self.assertEqual([v["score"] for v in (final["A"], final["B"], final["C"])], [100, 20, 0])
        self.assertEqual(list_contests()[0]["score"], 120)
        self.assertFalse(list_contests()[0]["final_pending"])
        self.assertEqual(grade_final(ws, None), final)

    def test_incomplete_snapshot_never_opens_practice(self):
        self.ticks += 60
        with closing(sqlite3.connect(self.ws.state / "final.sqlite3")) as db, db:
            db.execute("CREATE TABLE answers(problem TEXT PRIMARY KEY, source BLOB, result TEXT)")
            db.execute("INSERT INTO answers VALUES ('A', ?, NULL)", (b"contest",))
        self.assertFalse(snapshot_ready(self.exam))
        with self.assertRaises(ValueError):
            self.ws.prepare_upsolve()
        with self.assertRaisesRegex(ValueError, "记录不完整"):
            grade_final(self.ws, None)

    def test_manual_finish(self):
        self.exam.duration_minutes = None
        self.assertTrue(self.ws.prepare())
        self.assertFalse(contest_ended(self.exam))
        self.ws.finish()
        self.assertTrue(contest_ended(self.exam))
        grade_final(self.ws, lambda e, src: {p: verdict() for p in src})
        self.ws.prepare_upsolve()

    def test_collected_oi_does_not_reopen_on_an_earlier_system_time(self):
        self.ticks += 60
        official = grade_final(self.ws, lambda e, src: {p: verdict() for p in src})
        self.boot, self.ticks = "second-boot", 1.
        self.wall -= 3600
        reopened = CandidateWorkspace(self.exam, self.folder)
        with self.assertRaisesRegex(ValueError, "已结束"):
            reopened.submission("A")
        reopened.prepare_upsolve()
        self.assertEqual(saved_final(self.exam), official)
        self.assertEqual(list_contests()[0]["status"], "ended")

    def test_cli_does_not_collect_from_an_upsolve_directory(self):
        self.ticks += 60
        other = self.tmp / "practice"
        other.mkdir()
        with self.assertRaisesRegex(ValueError, "收卷"):
            self.ws.prepare_upsolve()
        with patch("sys.stderr", StringIO()), redirect_stdout(StringIO()):
            code = menu.main(["--exam", str(self.exam.path), "--workspace", str(other), "--upsolve", "A"])
        self.assertEqual(code, 2)
        self.assertEqual(CandidateWorkspace.previous(self.exam), self.ws.root)
        self.assertFalse(snapshot_ready(self.exam))
        self.assertFalse(list(other.iterdir()))

    def _app(self):
        app = SelfEval.__new__(SelfEval)
        app.root, app.exam, app.workspace = Mock(), self.exam, self.ws
        app.active = app.upsolving = app.icpc_lobby = app.waiting_for_start = False
        app.final_error = app.final_busy = app.final_presented = False
        app.final_score = app.clock_job = app.dialog = None
        app.oi_used = 1
        app.history_data = {}
        app.contest_widgets = []
        for name in ("clock_label", "go_btn", "open_btn", "home_panel", "home_btn", "upsolve_btn",
                     "stop_btn", "finish_btn", "book_btn", "paper_btn", "prob_box", "preparation",
                     "history", "count", "remember", "begin_final"):
            setattr(app, name, Mock())
        return app

    def test_foreground_expiration_timer_and_navigation(self):
        app = self._app()
        self.ticks += 59.75
        self.wall += 10800
        app.update_clock()
        app.clock_label.configure.assert_called_once_with(text="剩余时间  00:00:01")
        app.root.after.assert_called_once_with(250, app.update_clock)
        app.begin_final.assert_not_called()
        app.refresh_controls()
        app.go_btn.configure.assert_called_with(state="disabled", text="自测次数已用完")
        app.update_count()
        app.count.set.assert_called_with("自测已用完，仍可继续作答")
        self.ticks += .25
        app.update_clock()
        app.begin_final.assert_called_once()
        self.assertEqual(app.clock_label.configure.call_args.kwargs["text"], "比赛已结束  00:00:00")
        report = grade_final(self.ws, lambda e, src: {p: verdict(40) for p in src})
        app.history.insert.side_effect = ["a", "b", "c"]
        app.present_final(report)
        app.present_final(report)
        self.assertEqual(len(app.history_data), 3)
        app.refresh_controls()
        app.go_btn.configure.assert_called_with(state="normal", text="提交补题…")
        app.dialog = Mock()  # Exercise the button handler without opening a real Tk window.
        app.choose_test()
        self.assertTrue(app.upsolving)
        self.assertEqual(app.final_score, "赛后总分  80 / 300")
        app.history_data["practice"] = dict(time="10:00", mode="upsolve", pid="A")
        app.finish("practice", verdict(60))
        self.assertIn("补题 WA  60 分", app.history.item.call_args.kwargs["values"])

    def test_retry_controls_after_failed_grading(self):
        app = self._app()
        self.ticks += 60
        app.final_error = True
        app.refresh_controls()
        app.go_btn.configure.assert_called_with(state="normal", text="重试总评")
        app.upsolve_btn.grid_remove.assert_called()
        with self.assertRaises(RuntimeError):
            grade_final(self.ws, Mock(side_effect=RuntimeError("judge unavailable")))
        app.refresh_controls()
        app.go_btn.configure.assert_called_with(state="normal", text="提交补题…")
        app.upsolve_btn.configure.assert_called_with(state="normal", text="重试总评")
        self.assertTrue(app.enter_upsolving())
        app.after_contest_action()
        app.begin_final.assert_called_once()

    def test_background_clock(self):
        app = self._app()
        app.background_clocks = {}
        self.wall += 10800
        self.ticks += 59.5
        with patch("gui.Thread") as thread:
            app.watch_background(self.ws)
            thread.assert_not_called()
            delay, callback = app.root.after.call_args.args
            self.assertEqual(delay, 500)
            self.ticks += .5
            self.wall -= 21600
            callback()
            thread.return_value.start.assert_called_once()


if __name__ == "__main__":
    unittest.main()
