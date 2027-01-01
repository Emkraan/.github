"""actions/progress-wait: the four ways a wait can go (slow but working, really hung, failed early,
finished normally), for a wait on something else and for a command of its own, and every probe
against a small model of the GitHub API."""

import base64
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

TOOL = pathlib.Path(__file__).resolve().parents[1] / "actions/progress-wait/progress-wait"
sys.dont_write_bytecode = True
_loader = importlib.machinery.SourceFileLoader("progress_wait", str(TOOL))
_spec = importlib.util.spec_from_loader("progress_wait", _loader)
pw = importlib.util.module_from_spec(_spec)
sys.modules["progress_wait"] = pw
_loader.exec_module(pw)
Look = pw.Look
MIN = 60


class Script:
    """A probe that shows what its function says for the minute of the wait."""

    def __init__(self, at):
        self.at = at

    def look(self, now):
        return self.at(now / MIN)


def wait(goal, *others, stall=45, limit=240, poll=1):
    """Runs a wait on a clock of its own. (exit code, minutes it took, what it printed)."""
    now = [0.0]
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = pw.until(
            Script(goal),
            [Script(o) for o in others],
            "the release",
            stall * MIN,
            limit * MIN,
            poll * MIN,
            clock=lambda: now[0],
            sleep=lambda s: now.__setitem__(0, now[0] + s),
        )
    return code, now[0] / MIN, out.getvalue()


class Until(unittest.TestCase):
    def test_finished_normally(self):
        code, took, out = wait(lambda m: Look("done" if m >= 7 else "waiting", "", "live"))
        self.assertEqual((code, took), (pw.DONE, 7))
        self.assertIn("Done after 7 min", out)

    def test_slow_but_working_is_not_stopped(self):
        # A step ends every 30 minutes: three hours in all, far over every single stall.
        code, took, _ = wait(lambda m: Look("done" if m >= 180 else "waiting", str(m // 30)))
        self.assertEqual((code, took), (pw.DONE, 180))

    def test_really_hung_stops_after_the_stall_and_says_what_it_saw(self):
        code, took, out = wait(lambda m: Look("waiting", str(min(int(m), 20)), "1 running (pages)"))
        self.assertEqual((code, took), (pw.STUCK, 65))
        self.assertIn("::error::the release: stuck. Nothing moved for 45 min", out)
        self.assertIn("1 running (pages)", out)

    def test_failed_early_stops_at_once(self):
        code, took, out = wait(
            lambda m: Look("failed", "", "ci is red") if m >= 3 else Look("waiting", "")
        )
        self.assertEqual((code, took), (pw.FAILED, 3))
        self.assertIn("::error::the release: failed after 3 min: ci is red", out)

    def test_waiting_in_line_is_not_stuck(self):
        code, took, _ = wait(
            lambda m: Look("queued", "q") if m < 120 else Look("done" if m > 130 else "waiting", "")
        )
        self.assertEqual((code, took), (pw.DONE, 131))

    def test_the_limit_ends_what_moves_for_ever(self):
        code, took, out = wait(lambda m: Look("waiting", str(m)))
        self.assertEqual((code, took), (pw.OVER, 240))
        self.assertIn("the limit", out)

    def test_a_watched_probe_shows_progress_and_fails_the_wait_but_never_ends_it(self):
        def goal(m):
            return Look("done" if m >= 100 else "waiting", "old", "version is old")

        code, took, _ = wait(goal, lambda m: Look("waiting", str(m // 20)))
        self.assertEqual((code, took), (pw.DONE, 100))
        code, took, _ = wait(goal, lambda m: Look("done", "merged"))
        self.assertEqual((code, took), (pw.STUCK, 45))
        code, took, out = wait(goal, lambda m: Look("failed" if m > 9 else "waiting", "", "closed"))
        self.assertEqual((code, took), (pw.FAILED, 10))
        self.assertIn("closed", out)

    def test_the_goal_wins_over_a_watched_probe_that_failed(self):
        code, _, _ = wait(lambda m: Look("done", ""), lambda m: Look("failed", "", "red"))
        self.assertEqual(code, pw.DONE)

    def test_an_answer_that_cannot_be_read_is_neither_progress_nor_a_failure(self):
        def flaky(m):
            if m % 2:
                raise OSError("reset")
            return Look("done" if m >= 30 else "waiting", "same")

        self.assertEqual(wait(flaky)[:2], (pw.DONE, 30))

        def gone(m):
            raise OSError("no route")

        code, took, out = wait(gone)
        self.assertEqual((code, took), (pw.STUCK, 45))
        self.assertIn("cannot look: OSError no route", out)


class RunCommand(unittest.TestCase):
    """`run` with real processes; the times are short, the decisions are the same."""

    def go(self, code, stall="1s", limit="30s"):
        t0 = time.monotonic()
        got = subprocess.run(
            [str(TOOL), "run", "--stall", stall, "--max", limit, "--", sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=60,
        )
        return got.returncode, time.monotonic() - t0, got.stdout

    def test_finished_normally_keeps_the_exit_code_and_the_output(self):
        self.assertEqual(self.go("print('hello')")[::2], (0, "hello\n"))
        self.assertEqual(self.go("import sys; sys.exit(7)")[0], 7)

    def test_slow_but_printing_is_not_stopped(self):
        code, took, out = self.go(
            "import time\nfor i in range(10): time.sleep(.3); print(i, flush=True)"
        )
        self.assertEqual((code, out.split()), (0, [str(i) for i in range(10)]))
        self.assertGreater(took, 2.5)

    def test_slow_and_silent_but_computing_is_not_stopped(self):
        busy = "import time\nend = time.time() + 4\nwhile time.time() < end: pass\nprint('ok')"
        self.assertEqual(self.go(busy, stall="2s")[::2], (0, "ok\n"))

    def test_a_child_that_computes_counts(self):
        busy = "import time\nend = time.time() + 4\nwhile time.time() < end: pass"
        code = f"import subprocess, sys; subprocess.run([sys.executable, '-c', {busy!r}])"
        self.assertEqual(self.go(code, stall="2s")[0], 0)

    def test_really_hung_is_stopped_with_its_children_and_named(self):
        with tempfile.TemporaryDirectory() as d:
            pid_file = pathlib.Path(d) / "pid"
            code, took, out = self.go(
                "import subprocess\n"
                "p = subprocess.Popen(['sleep', '600'], start_new_session=True)\n"
                f"open({str(pid_file)!r}, 'w').write(str(p.pid))\np.wait()"
            )
            self.assertEqual(code, pw.STUCK)
            self.assertLess(took, 15)
            self.assertIn("stuck. It printed nothing and used no CPU", out)
            self.assertIn("sleep 600", out)
            time.sleep(0.2)
            with self.assertRaises(ProcessLookupError):
                os.kill(int(pid_file.read_text()), 0)

    def test_the_limit_ends_a_command_that_prints_for_ever(self):
        code, _, out = self.go(
            "import time\nwhile True: print(1, flush=True); time.sleep(.1)", limit="2s"
        )
        self.assertEqual(code, pw.OVER)
        self.assertIn("the limit", out)


class FakeGitHub(BaseHTTPRequestHandler):
    answers = {}
    asked = []
    tokens = []

    def _send(self, method):
        type(self).asked.append((method, self.path))
        type(self).tokens.append(self.headers.get("Authorization") or "")
        got = self.answers.get(self.path if method == "GET" else f"{method} {self.path}")
        code, body = (404, {}) if got is None else got if isinstance(got, tuple) else (200, got)
        body = json.dumps(body).encode()
        tag = f'"{hash(body)}"'
        if code == 200 and self.headers.get("If-None-Match") == tag:
            code, body = 304, b""
        self.send_response(code)
        self.send_header("ETag", tag)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self._send("GET")

    def do_PUT(self):
        self._send("PUT")

    def do_POST(self):
        self._send("POST")

    def log_message(self, *_a):
        pass


def check(id_, name, status="completed", conclusion="success", app="github-actions"):
    return {
        "id": id_,
        "name": name,
        "status": status,
        "conclusion": conclusion if status == "completed" else None,
        "app": {"slug": app},
    }


class Probes(unittest.TestCase):
    HEAD = "/repos/o/r/pulls?head=o%3Apin&state=all&per_page=1"

    def setUp(self):
        FakeGitHub.answers, FakeGitHub.asked, FakeGitHub.tokens = {}, [], []
        self.web = ThreadingHTTPServer(("127.0.0.1", 0), FakeGitHub)
        threading.Thread(target=self.web.serve_forever, daemon=True).start()
        self.addCleanup(self.web.server_close)
        self.addCleanup(self.web.shutdown)
        self.url = f"http://127.0.0.1:{self.web.server_port}"
        env = mock.patch.dict(os.environ, {"GITHUB_API_URL": self.url, "KEY": "k"})
        env.start()
        self.addCleanup(env.stop)

    def pull(self, state="open", mergeable="blocked", merged=False, sha="s1", checks=()):
        FakeGitHub.answers[self.HEAD] = [{"number": 5}]
        FakeGitHub.answers["/repos/o/r/pulls/5"] = {
            "state": state,
            "mergeable_state": mergeable,
            "merged": merged,
            "merged_at": "x" if merged else None,
            "merge_commit_sha": "m1",
            "head": {"sha": sha},
        }
        FakeGitHub.answers[f"/repos/o/r/commits/{sha}/check-runs?per_page=100&page=1"] = {
            "total_count": len(checks),
            "check_runs": list(checks),
        }

    def look(self, p, now=0.0):
        with contextlib.redirect_stdout(io.StringIO()):
            return p.look(now)

    def main_has(self, text):
        FakeGitHub.answers["/repos/o/r/contents/a/b.yml?ref=main"] = {
            "content": base64.b64encode(text.encode()).decode()
        }

    def test_pull_request_from_not_open_to_merged(self):
        p = pw.probe("pr repo=o/r head=pin")
        FakeGitHub.answers[self.HEAD] = []
        self.assertEqual(self.look(p).state, "waiting")
        self.pull(checks=[check(1, "ci", "queued")])
        self.assertEqual(self.look(p).state, "queued")
        self.pull(checks=[check(1, "js", "in_progress"), check(2, "ci", "queued")])
        steps = [{"number": 1, "status": "completed"}, {"number": 2, "status": "in_progress"}]
        FakeGitHub.answers["/repos/o/r/actions/jobs/1"] = {"steps": steps}
        first = self.look(p)
        self.assertEqual(first.state, "waiting")
        self.assertIn("1 running (js), 1 waiting for a runner (ci)", first.note)
        self.assertEqual(self.look(p).mark, first.mark)
        steps[1]["status"] = "completed"  # the next step of a running job is progress
        self.assertNotEqual(self.look(p).mark, first.mark)
        self.pull(state="closed", merged=True)
        self.assertEqual(self.look(p).state, "done")

    def test_then_waits_for_a_job_on_the_merge_commit(self):
        p = pw.probe("pr repo=o/r head=pin then=deploy")
        self.pull(state="closed", merged=True)
        after = "/repos/o/r/commits/m1/check-runs?per_page=100&page=1"
        for jobs, state in (
            ([], "waiting"),
            ([check(1, "deploy", "queued")], "queued"),
            ([check(1, "deploy", "in_progress"), check(2, "x", conclusion="failure")], "waiting"),
            ([check(1, "deploy", conclusion="failure")], "failed"),
            ([check(1, "deploy")], "done"),
        ):
            FakeGitHub.answers[after] = {"total_count": len(jobs), "check_runs": jobs}
            self.assertEqual(self.look(p).state, state)

    def test_an_app_gets_a_new_token_before_the_old_one_ends(self):
        with tempfile.TemporaryDirectory() as d:
            key = f"{d}/key"
            made = ["openssl", "genrsa", "-out", key, "2048"]
            subprocess.run(made, check=True, capture_output=True)
            env = {"BOT_ID": "Iv1", "BOT_KEY": pathlib.Path(key).read_text()}
            with mock.patch.dict(os.environ, env):
                p = pw.probe("pr repo=o/r head=pin app=BOT")
                self.pull()
                FakeGitHub.answers["/repos/o/r/installation"] = {"id": 3}
                made = "POST /app/installations/3/access_tokens"
                FakeGitHub.answers[made] = {"token": "first"}
                self.look(p)
                self.look(p)
                self.assertEqual(FakeGitHub.tokens[-1], "Bearer first")
                FakeGitHub.answers[made] = {"token": "second"}
                later = time.time() + 46 * 60
                with mock.patch.object(pw.time, "time", lambda: later):
                    self.look(p)
                self.assertEqual(FakeGitHub.tokens[-1], "Bearer second")
                self.assertEqual(sum(m == "POST" for m, _ in FakeGitHub.asked), 2)
            head, claims, signature = FakeGitHub.tokens[0].removeprefix("Bearer ").split(".")
            pad = "=" * (-len(claims) % 4)
            self.assertEqual(json.loads(base64.urlsafe_b64decode(claims + pad))["iss"], "Iv1")
            self.assertTrue(head and signature)

    def test_a_new_commit_is_progress(self):
        p = pw.probe("pr repo=o/r head=pin")
        self.pull(sha="s1")
        first = self.look(p).mark
        self.pull(sha="s2")
        self.assertNotEqual(self.look(p).mark, first)

    def test_a_red_required_check_fails_after_time_for_a_second_run(self):
        p = pw.probe("pr repo=o/r head=pin red=6m")
        red = [check(1, "ci", conclusion="failure")]
        self.pull(checks=red)
        self.assertEqual(self.look(p, 0).state, "waiting")
        self.pull(checks=[check(3, "ci", "in_progress")])
        self.assertEqual(self.look(p, 300).state, "waiting")
        self.pull(checks=red)
        self.assertEqual(self.look(p, 600).state, "waiting")
        got = self.look(p, 960)
        self.assertEqual(got.state, "failed")
        self.assertIn("o/r#5 has red checks: ci", got.note)

    def test_a_red_check_that_is_not_required_does_not_fail(self):
        p = pw.probe("pr repo=o/r head=pin red=0s")
        self.pull(
            mergeable="unstable", checks=[check(1, "ci"), check(2, "extra", conclusion="failure")]
        )
        self.assertEqual(self.look(p).state, "waiting")
        running = [check(2, "extra", conclusion="failure"), check(3, "x", "in_progress", app="eir")]
        self.pull(checks=running)
        self.assertEqual(self.look(p).state, "waiting")

    def test_closed_fails_unless_main_has_it(self):
        p = pw.probe("pr repo=o/r head=pin main=a/b.yml:sha-abc")
        self.pull(state="closed")
        self.main_has("image: x:sha-abcd\n")  # a longer tag is another tag
        self.assertEqual(self.look(p).state, "failed")
        self.main_has("image: x:sha-abc\n")
        self.assertEqual(self.look(p).state, "done")

    def test_no_pull_request_because_main_has_it_already(self):
        p = pw.probe("pr repo=o/r head=pin main=a/b.yml:sha-abc")
        FakeGitHub.answers[self.HEAD] = []
        self.main_has("image: x:sha-abc")
        self.assertEqual(self.look(p).state, "done")

    def test_a_conflict_fails_after_a_while(self):
        p = pw.probe("pr repo=o/r head=pin red=6m")
        self.pull(mergeable="dirty")
        self.assertEqual(self.look(p, 0).state, "waiting")
        self.assertEqual(self.look(p, 400).state, "failed")

    def test_behind_is_updated_once_for_each_commit(self):
        p = pw.probe("pr repo=o/r head=pin update=1")
        FakeGitHub.answers["PUT /repos/o/r/pulls/5/update-branch"] = {}
        self.pull(mergeable="behind")
        self.look(p)
        self.look(p)
        self.pull(mergeable="behind", sha="s2")
        self.look(p)
        self.assertEqual(sum(m == "PUT" for m, _ in FakeGitHub.asked), 2)

    def run_row(self, id_=9, status="in_progress", conclusion=None):
        return {
            "id": id_,
            "name": "deploy",
            "status": status,
            "conclusion": conclusion,
            "html_url": "u",
            "head_branch": "main",
        }

    def test_a_run_for_the_merge_of_a_pull_request(self):
        p = pw.probe("run repo=o/r workflow=d.yml head=pin")
        runs = "/repos/o/r/actions/workflows/d.yml/runs?head_sha=m1&per_page=1"
        self.pull()
        self.assertEqual(self.look(p).state, "waiting")
        self.pull(state="closed", merged=True)
        FakeGitHub.answers[runs] = {"workflow_runs": []}
        self.assertEqual(self.look(p).state, "waiting")
        FakeGitHub.answers[runs] = {"workflow_runs": [self.run_row()]}
        jobs = "/repos/o/r/actions/runs/9/jobs?per_page=100"
        FakeGitHub.answers[jobs] = {"jobs": [check(1, "deploy", "queued")]}
        self.assertEqual(self.look(p).state, "queued")
        FakeGitHub.answers[jobs] = {"jobs": [check(1, "deploy", "in_progress")]}
        self.assertEqual(self.look(p).state, "waiting")
        for conclusion, state in (("success", "done"), ("failure", "failed")):
            row = self.run_row(status="completed", conclusion=conclusion)
            FakeGitHub.answers[runs] = {"workflow_runs": [row]}
            self.assertEqual(self.look(p).state, state)

    def test_a_cancelled_run_that_a_newer_one_replaced_is_followed(self):
        p = pw.probe("run repo=o/r workflow=d.yml sha=m1")
        base = "/repos/o/r/actions/workflows/d.yml/runs?"
        old = self.run_row(9, "completed", "cancelled")
        FakeGitHub.answers[f"{base}head_sha=m1&per_page=1"] = {"workflow_runs": [old]}
        FakeGitHub.answers[f"{base}branch=main&per_page=1"] = {"workflow_runs": [old]}
        self.assertEqual(self.look(p).state, "failed")
        new = self.run_row(10, "completed", "success")
        FakeGitHub.answers[f"{base}branch=main&per_page=1"] = {"workflow_runs": [new]}
        self.assertEqual(self.look(p).state, "done")

    def test_http_wants_every_field_and_sees_each_change(self):
        FakeGitHub.answers["/health"] = {"sha": "old", "ready": True, "a": {"b": "x"}}
        p = pw.probe(f"http url={self.url}/health field=sha equals=new and=ready:true header=X:KEY")
        old = self.look(p)
        self.assertEqual((old.state, old.note), ("waiting", "sha is old, ready is true"))
        FakeGitHub.answers["/health"] = (503, {})
        self.assertNotEqual(self.look(p).mark, old.mark)
        FakeGitHub.answers["/health"] = {"sha": "new", "ready": False}
        self.assertEqual(self.look(p).state, "waiting")
        FakeGitHub.answers["/health"] = {"sha": "new", "ready": True}
        self.assertEqual(self.look(p).state, "done")
        nested = pw.probe(f"http url={self.url}/health field=a.b equals=x")
        self.assertEqual(self.look(nested).state, "waiting")
        self.assertEqual(self.look(pw.probe("http url=http://127.0.0.1:9/")).mark, "down")

    def test_http_values_that_fail_or_wait_in_line(self):
        p = pw.probe(
            f"http url={self.url}/d field=state equals=READY fail=ERROR,CANCELED queued=QUEUED"
        )
        for value, state in (
            ("QUEUED", "queued"),
            ("BUILDING", "waiting"),
            ("ERROR", "failed"),
            ("CANCELED", "failed"),
            ("READY", "done"),
        ):
            FakeGitHub.answers["/d"] = {"state": value}
            self.assertEqual(self.look(p).state, state)

    def test_a_command_says_its_state_with_its_exit_code(self):
        for code, state in ((0, "done"), (1, "waiting"), (3, "failed"), (4, "queued")):
            got = self.look(pw.probe(f"cmd sh -c 'echo one; echo two; exit {code}'"))
            self.assertEqual((got.state, got.mark, got.note), (state, "one\ntwo", "two"))

    def test_an_unchanged_answer_is_not_paid_for_twice(self):
        gh = pw.GitHub("GH_TOKEN")
        FakeGitHub.answers["/x"] = {"a": 1}
        self.assertEqual([gh.call("/x"), gh.call("/x")], [{"a": 1}] * 2)

    def test_wrong_use_is_refused(self):
        for spec in ("pr repo=o/r", "run repo=o/r workflow=a", "nope a=b", "http url=u x=1",
                     "http url=u header=X:NOT_SET", "pr o/r", "cmd",
                     "pr repo=o/r head=a app=NOT_SET"):  # fmt: skip
            with (
                self.subTest(spec),
                contextlib.redirect_stderr(io.StringIO()),
                self.assertRaises(SystemExit) as e,
            ):
                pw.main(["until", spec])
            self.assertEqual(e.exception.code, 2)


class Durations(unittest.TestCase):
    def test_both_ways(self):
        self.assertEqual([pw.seconds(t) for t in ("90", "90s", "15m", "1.5h")], [90, 90, 900, 5400])
        self.assertEqual(pw.spoken(5400 * 2), "3 h 0 min")

    def test_the_action_puts_the_tool_on_the_path(self):
        text = (TOOL.parent / "action.yml").read_text()
        self.assertTrue(re.search(r"GITHUB_PATH", text) and os.access(TOOL, os.X_OK))


if __name__ == "__main__":
    unittest.main()
