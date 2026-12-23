"""Student's terminal interface. The desktop and terminal open the same contest."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import select
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import time

from candidate import (CandidateWorkspace, contest_clock, contest_ended, last_workspace,
                       require_contest_started, validate_selection)
from exam import Exam, contest_start, judge_exam, judge_final_oi
from final_round import grade_final, ioi_scores, saved_final, snapshot_ready
from history import oi_submission_count, require_upsolve, reserve_oi_submission


def open_workspace(exam, directory, prompt, submitting=False):
    if directory is None:
        previous = CandidateWorkspace.previous(exam) if submitting else last_workspace()
        if prompt:
            hint = f"（回车使用 {previous}）" if previous else ""
            directory = input(f"请选择一个已有的选手目录{hint}\n> ").strip() or previous
        else:
            directory = previous
        if not directory:
            raise ValueError("请先用 --workspace DIR 指定一个已有的选手目录。")
    return CandidateWorkspace(exam, directory)


def submit_batch(exam, submissions, *, submitted_at=None, upsolve=False):
    validate_selection(exam, [pid for pid, source in submissions])
    mode = "upsolve" if upsolve else ("samples" if exam.style == "oi" else "full")
    if mode == "samples":
        used = reserve_oi_submission(exam)
        print(f"自测已提交 {used} / {exam.oi_submission_limit} 次")
    print("正在评测…", flush=True)
    results = [(pid, judge_exam(exam.path, pid, source, mode, submitted_at=submitted_at))
               for pid, source in submissions]
    if exam.style == "ioi":
        best = ioi_scores(exam, include_upsolve=upsolve)
    code = 0
    for pid, result in results:
        if exam.style == "ioi" and result.get("score") is not None:
            print(f"{exam.problem_label(pid)}　{result['summary']}　历史最佳 {best.get(pid, 0):g}")
        else:
            print(f"{exam.problem_label(pid)}　{result['summary']}")
        for case in result["cases"]:
            memory = "—" if case["memory_kb"] is None else f"{case['memory_kb']} KiB"
            detail = case.get("message", "")
            if not detail and "max_score" in case:
                detail = f"得分 {case['score']:g}/{case['max_score']:g}"
                if "queries" in case:
                    detail += f"，最大询问次数 {case['queries']}"
            print(f"{case['number']:>5}  {case['status']:5}  {case['time_ms']:8} ms  "
                  f"{memory:>12}  {detail}")
        if result.get("diagnostic"):
            print(result["diagnostic"])
        if result["status"] != "AC":
            code = max(code, 2 if result["status"] == "ERROR" else 1)
    if exam.style == "ioi":
        label = "含补题总分" if upsolve else "当前总分"
        print(f"{label}  {sum(best.values()):g}")
    return code


def final_report(workspace):
    exam = workspace.exam
    if exam.style == "ioi":
        scores = ioi_scores(exam)
        print("终场成绩")
        for row in exam.problems:
            print(f"{exam.problem_label(row['id'])}　{scores.get(row['id'], 0):g}/{row['points']:g}")
        print(f"总分  {sum(scores.values()):g}/{sum(row['points'] for row in exam.problems):g}")
        return 0
    results = saved_final(exam)
    if results is None:
        print("比赛已结束，正在评测全部试题…", flush=True)
        results = grade_final(workspace, judge_final_oi)
    print("终场成绩")
    for pid in exam.ids:
        result = results[pid]
        print(f"{exam.problem_label(pid)}　{result['score']:g}/{result['max_score']:g}　{result['status']}　{result['summary']}")
        for point in result.get("cases", []):
            text = f"  测试点 {point['number']}　{point['status']}　{point['score']:g}/{point['max_score']:g}"
            if "queries" in point:
                text += f"　最大询问次数 {point['queries']}"
            print(text)
    total = sum(r["score"] for r in results.values())
    maximum = sum(r["max_score"] for r in results.values())
    print(f"总分  {total:g}/{maximum:g}")
    return 0


def submit_questions(workspace, ids, *, upsolve=False):
    exam = workspace.exam
    selected = list(dict.fromkeys(ids))
    validate_selection(exam, selected)
    sources = [(pid, workspace.submission(pid, upsolve=upsolve)) for pid in selected]
    with TemporaryDirectory(prefix="selfeval-submit-") as scratch:
        batch = []
        for pid, source in sources:
            snapshot = Path(scratch) / (pid + source.suffix)
            shutil.copyfile(source, snapshot)
            batch.append((pid, snapshot))
        clock = contest_clock(exam)
        submitted_at = clock.now
        if not upsolve and clock.ended:
            raise ValueError("比赛已结束，已停止接收提交。")
        if upsolve or exam.style != "oi" or clock.deadline is None:
            return submit_batch(exam, batch, submitted_at=submitted_at, upsolve=upsolve)

        # Collect final answers on time even if a sample compilation is still running.
        done = Event()
        def on_deadline():
            while True:
                reading = contest_clock(exam)
                if reading.ended:
                    break
                if done.wait(min(1, reading.deadline - reading.now)):
                    return
            grade_final(workspace, judge_final_oi)

        with ThreadPoolExecutor(max_workers=1) as pool:
            watcher = pool.submit(on_deadline)
            try:
                return submit_batch(exam, batch, submitted_at=submitted_at)
            finally:
                done.set()
                watcher.result()


def post_contest(workspace, *, interactive=False):
    try:
        code = final_report(workspace)
    except (ValueError, OSError, RuntimeError) as error:
        if not snapshot_ready(workspace.exam):
            raise
        print(f"总评未完成，重新打开可重试。已收卷，可以补题。{error}", file=sys.stderr)
        code = 2
    if workspace.exam.style != "oi":
        return code
    print("赛后可用 --upsolve A 补题。补题不改变正式成绩，不扣自测次数。")
    if interactive:
        workspace.prepare_upsolve()
        while True:
            ids = input("输入补题题号，多题用空格分隔（回车退出）\n> ").split()
            if not ids:
                break
            try:
                submit_questions(workspace, ids, upsolve=True)
            except (OSError, ValueError) as error:
                print(error, file=sys.stderr)
    return code


def interactive_menu(exam, workspace):
    prompt = ("输入本次自测的题号，多题用空格分隔（回车退出）" if exam.style == "oi" else
              "输入本次提交的一道题号（回车退出）")
    if exam.style == "oi" and exam.duration_minutes is None:
        prompt += "，输入 /finish 交卷并评测全部试题"
    while True:
        clock = contest_clock(exam)
        if exam.style == "standard" and clock.ended:
            print("本轮练习已结束，可重新打开比赛并使用 --start 开始新一轮。" if exam.starts_at is None else "比赛已结束。")
            return 0
        if clock.ended:
            return post_contest(workspace, interactive=True)
        print(prompt + "\n> ", end="", flush=True)
        if clock.deadline is not None:
            while not clock.ended:
                seconds = clock.deadline - clock.now
                if select.select([sys.stdin], [], [], min(seconds, 1))[0]:
                    break
                clock = contest_clock(exam)
            if contest_ended(exam):
                print()
                continue
        selection = input().strip()
        if not selection:
            return 0
        words = selection.split()
        try:
            if selection == "/finish" and exam.style == "oi" and exam.duration_minutes is None:
                workspace.finish()
                return post_contest(workspace, interactive=True)
            submit_questions(workspace, words)
        except (OSError, ValueError) as exc:
            print(exc, file=sys.stderr)


def main(argv=None):
    default = Path(__file__).resolve().with_name("contest.seexam")
    ap = argparse.ArgumentParser(description="Linux 选手自测")
    ap.add_argument("--exam", default=str(default), help="比赛文件 .seexam")
    ap.add_argument("items", nargs="*", metavar="题号", help="本轮提交的若干题号")
    ap.add_argument("--workspace", type=Path, metavar="DIR", help="选手目录，以后可只输入题号")
    begin = ap.add_mutually_exclusive_group()
    begin.add_argument("--start", action="store_true", help="立即开始自由练习赛")
    begin.add_argument("--start-at", metavar="DATETIME", help="预约自由练习赛的开赛时间，如 '2026-12-05 09:00'")
    ap.add_argument("--finish", action="store_true", help="不限时 OI 比赛交卷，评测全部试题")
    ap.add_argument("--upsolve", action="store_true", help="赛后补题，例如 --upsolve A")
    ap.add_argument("--full", action="store_true", help=argparse.SUPPRESS)
    ap.add_argument("--pdf", type=Path, help="导出整册 PDF；给出题号则导出该题")
    a = ap.parse_args(argv)
    try:
        if not default.exists() and Path(a.exam) == default:
            ap.error("请用 --exam FILE.seexam 指定要打开的赛包。")
        if a.upsolve and (not a.items or a.start or a.start_at is not None or a.finish or a.pdf or a.full):
            ap.error("--upsolve 需要给出题号，不能同时开赛、交卷或导出题面")
        e = Exam(a.exam)
        if a.pdf:
            if a.workspace or len(a.items) > 1 or a.start or a.start_at is not None or a.finish or a.full:
                ap.error("--pdf 仅与题号及 --exam 一起使用")
            e.export_pdf(a.pdf, a.items[0] if a.items else None)
            return 0
        if e.style == "oi" and a.full:
            raise ValueError("OI 比赛在赛中只评测公开样例，交卷后统一评测正式数据。")
        if a.finish and (a.items or a.start or a.full):
            ap.error("--finish 应单独交卷")
        if a.start_at is not None and (a.items or a.finish or a.full):
            ap.error("--start-at 应单独预约")
        print(e.title)
        interactive = sys.stdin.isatty()
        if a.upsolve:
            # A practice directory must never become the official source tree
            # just because a user submitted --upsolve before collection.
            require_upsolve(e)
        action = bool(a.items) or a.finish or (e.style in ("oi", "ioi") and contest_ended(e) and
                                               CandidateWorkspace.previous(e) is not None)
        ws = open_workspace(e, a.workspace, interactive and not action, submitting=action)
        if a.upsolve:
            return submit_questions(ws, a.items, upsolve=True)
        if a.start_at is not None:
            requested = contest_start(a.start_at, allow_local=True)
            ws.start(at=requested.timestamp())
            print(f"已预约开赛  {requested.astimezone():%Y-%m-%d %H:%M:%S %z}")
            return 0
        if a.start:
            ws.start()
        if a.finish:
            ws.finish()
        if e.style in ("oi", "ioi") and contest_ended(e):
            return post_contest(ws, interactive=interactive and not (a.items or a.finish or a.start))
        ids = list(dict.fromkeys(a.items))
        if ids:
            require_contest_started(e)
            result = submit_questions(ws, ids)
            if e.style in ("oi", "ioi") and contest_ended(e):
                return post_contest(ws)
            return result
        waiting = not ws.ready and ws.start_time is not None
        if waiting:
            local_start = datetime.fromtimestamp(ws.start_time).astimezone()
            print(f"开赛时间  {local_start:%Y-%m-%d %H:%M:%S %z}", flush=True)
            if not interactive:
                return 0
            while not ws.prepare():
                time.sleep(min(1, max(0, ws.start_time - time.time())))
        free_icpc = e.style == "standard" and e.starts_at is None
        if free_icpc and not a.start and not waiting:
            action_label = "继续比赛" if ws.ready and not contest_ended(e) else "开始比赛"
            if not interactive:
                print(f"已准备，使用 --start {action_label}。")
                return 0
            if input(f"输入 start {action_label}（回车退出）\n> ").strip().lower() != "start":
                return 0
            ws.start()
        elif not ws.ready:
            if not interactive:
                print("已准备，使用 --start 开始比赛。")
                return 0
            if input("输入 start 开始比赛（回车退出）\n> ").strip().lower() != "start":
                return 0
            ws.start()
        if e.style == "standard" and contest_ended(e):
            print("比赛已结束。")
            return 0
        clock = contest_clock(e)
        if clock.deadline is not None:
            finish = datetime.fromtimestamp(time.time() + (clock.deadline - clock.now)).astimezone()
            print(f"结束时间  {finish:%Y-%m-%d %H:%M:%S %z}")
        if e.style == "oi":
            print(f"自测已提交 {oi_submission_count(e)} / {e.oi_submission_limit} 次")
        for row in e.problems:
            print(f"  {e.problem_label(row['id'])}")
        if interactive:
            return interactive_menu(e, ws)
        return 0
    except (EOFError, KeyboardInterrupt):
        return 0
    except (OSError, ValueError, RuntimeError, KeyError, ImportError) as exc:
        print(exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
