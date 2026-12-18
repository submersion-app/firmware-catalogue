import email.message
import io
import http.client
import json
import re
import socket
import ssl
import tempfile
import threading
import unittest
import urllib.error
from datetime import date, timedelta
from pathlib import Path

from fwcat import catalogue
from fwcat.publish import apply_entry, publish
from fwcat.watch import (
    ANNOUNCED_DAYS,
    MAX_BYTES,
    RETRY_DELAYS_SECONDS,
    TIMEOUT_SECONDS,
    FetchError,
    Finding,
    ParseError,
    Watcher,
    branch_name,
    fetch,
    run,
)

TODAY = date(2026, 11, 27)
PAGE = "https://maker.example.org/firmware"


def data_dir(tmp: str) -> Path:
    folder = Path(tmp)
    content = {"models": [{
        "id": "maker-thing",
        "manufacturer": "Maker",
        "model": "Thing",
        "equipmentTypes": ["computer"],
        "releases": [
            {"version": "V12", "reportedAs": ["12"], "date": "2026-06-01", "source": PAGE},
            {"version": "V11", "date": "2026-01-01", "source": PAGE},
        ],
    }]}
    (folder / "maker.json").write_text(catalogue.dump(content), encoding="utf-8")
    return folder


def watcher(parse) -> Watcher:
    return Watcher(maker="maker", data_file="maker.json", urls=(PAGE,),
                   model_ids=("maker-thing",), parse=parse)


def finds(version, day=None, model_id="maker-thing"):
    return lambda pages: [Finding(model_id, version, PAGE, date=day)]


class RunTest(unittest.TestCase):
    def plan(self, parse, fetcher=lambda url: "<html></html>", today=TODAY):
        with tempfile.TemporaryDirectory() as tmp:
            return run([watcher(parse)], fetcher, data_dir(tmp), today)

    def test_a_known_version_proposes_nothing(self):
        for spelling in ["V12", "v12", "12"]:
            plan = self.plan(finds(spelling))
            self.assertEqual((plan.proposals, plan.failures, plan.healthy), ([], [], ["maker"]))

    def test_a_new_version_is_proposed(self):
        plan = self.plan(finds("V13", "2026-11-20"))
        self.assertEqual(plan.failures, [])
        [proposal] = plan.proposals
        self.assertEqual(proposal["entry"], {"version": "V13", "date": "2026-11-20", "source": PAGE})
        self.assertEqual(proposal["branch"], "watcher/maker-thing-v13")
        self.assertEqual(proposal["file"], "maker.json")
        self.assertIn("Maker Thing: firmware V13", proposal["title"])
        self.assertIn("summary", proposal["body"])

    def test_a_fetch_error_is_a_failure(self):
        def broken(url):
            raise OSError("HTTP Error 503")
        plan = self.plan(finds("V13"), fetcher=broken)
        [item] = plan.failures
        self.assertIn("503", item["reason"])
        self.assertEqual(plan.proposals, [])
        self.assertEqual(plan.healthy, [])

    def test_a_parser_error_is_a_failure(self):
        def parse(pages):
            raise ParseError("no release table")
        plan = self.plan(parse)
        self.assertIn("no release table", plan.failures[0]["reason"])

    def test_a_missing_model_is_a_failure(self):
        plan = self.plan(lambda pages: [])
        self.assertIn("no version found", plan.failures[0]["reason"])

    def test_an_unlisted_model_is_a_failure(self):
        plan = self.plan(finds("V13", model_id="maker-other"))
        self.assertIn("does not cover", plan.failures[0]["reason"])

    def test_something_that_is_not_a_version_is_a_failure(self):
        plan = self.plan(finds("Download the latest firmware here for your computer now " * 2))
        self.assertIn("does not look like a version", plan.failures[0]["reason"])

    def test_an_older_version_than_the_catalogue_is_a_failure(self):
        plan = self.plan(finds("V10", "2025-06-01"))
        self.assertEqual(plan.proposals, [])
        self.assertIn("older than", plan.failures[0]["reason"])

    def test_an_announced_release_waits_for_its_date(self):
        # Makers publish notes ahead of a rollout (Suunto 2.58.30, issue #8).
        plan = self.plan(finds("V13", "2026-12-20"))
        self.assertEqual((plan.proposals, plan.failures, plan.healthy), ([], [], ["maker"]))
        self.assertEqual(plan.upcoming, [
            {"maker": "maker", "modelId": "maker-thing", "version": "V13", "date": "2026-12-20"}])

    def test_an_announced_release_is_proposed_on_its_date(self):
        plan = self.plan(finds("V13", "2026-12-20"), today=date(2026, 12, 20))
        self.assertEqual((plan.failures, plan.upcoming), ([], []))
        [proposal] = plan.proposals
        self.assertEqual(proposal["entry"], {"version": "V13", "date": "2026-12-20", "source": PAGE})

    def test_the_announcement_window_ends_after_its_last_day(self):
        last_day = (TODAY + timedelta(days=ANNOUNCED_DAYS)).isoformat()
        self.assertEqual(self.plan(finds("V13", last_day)).failures, [])
        too_far = (TODAY + timedelta(days=ANNOUNCED_DAYS + 1)).isoformat()
        plan = self.plan(finds("V13", too_far))
        self.assertEqual((plan.proposals, plan.upcoming, plan.healthy), ([], [], []))
        self.assertIn(f"date {too_far} is in the future", plan.failures[0]["reason"])

    def test_an_announced_release_still_counts_as_the_models_finding(self):
        both = lambda pages: [Finding("maker-thing", "V13", PAGE, date="2026-12-20"),
                              Finding("maker-thing", "V12", PAGE)]
        plan = self.plan(both)
        self.assertIn("found 'maker-thing' twice", plan.failures[0]["reason"])
        self.assertEqual(plan.upcoming, [])

    def test_branch_names_are_safe(self):
        self.assertEqual(branch_name("a-b", "Build 4567 (beta)"), "watcher/a-b-build-4567-beta")
        self.assertEqual(branch_name("a-b", "1.2.3"), "watcher/a-b-1-2-3")


class FakeGit:
    """Records commands and answers the gh queries publish asks."""

    def __init__(self, prs=(), issues=()):
        self.commands: list[list[str]] = []
        self.prs = list(prs)
        self.issues = list(issues)

    def __call__(self, command):
        self.commands.append(command)
        if command[:3] == ["gh", "pr", "list"]:
            branch = command[command.index("--head") + 1]
            return json.dumps([{"number": 1}] if branch in self.prs else [])
        if command[:3] == ["gh", "issue", "list"]:
            return json.dumps(self.issues)
        return ""

    def ran(self, *prefix):
        return [c for c in self.commands if c[:len(prefix)] == list(prefix)]


class PublishTest(unittest.TestCase):
    def proposal(self):
        return {
            "maker": "maker", "modelId": "maker-thing", "file": "maker.json",
            "entry": {"version": "V13", "source": PAGE},
            "branch": "watcher/maker-thing-v13", "title": "Maker Thing: firmware V13",
            "body": "body",
        }

    def test_a_proposal_opens_a_pr_and_dispatches_ci(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = data_dir(tmp)
            git = FakeGit()
            code = publish({"proposals": [self.proposal()], "failures": [], "healthy": ["maker"]},
                           git, TODAY, folder)
            self.assertEqual(code, 0)
            content = catalogue.load_json(folder / "maker.json")
            self.assertEqual(content["models"][0]["releases"][0]["version"], "V13")
        self.assertEqual(len(git.ran("gh", "pr", "create")), 1)
        self.assertEqual(git.ran("gh", "workflow", "run"),
                         [["gh", "workflow", "run", "ci.yml", "--ref", "watcher/maker-thing-v13"]])
        self.assertEqual(git.ran("git", "push"),
                         [["git", "push", "--force", "origin", "watcher/maker-thing-v13"]])
        # It never pushes main and always returns to it.
        self.assertFalse(any("main" == c[-1] for c in git.ran("git", "push")))
        self.assertIn(["git", "switch", "--force", "main"], git.commands)

    def test_a_proposal_with_any_pr_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            git = FakeGit(prs=["watcher/maker-thing-v13"])
            publish({"proposals": [self.proposal()], "failures": [], "healthy": []},
                    git, TODAY, data_dir(tmp))
        self.assertEqual(git.ran("gh", "pr", "create"), [])
        self.assertEqual(git.ran("git", "switch"), [])

    def test_an_invalid_proposal_is_not_pushed(self):
        proposal = self.proposal()
        proposal["entry"] = {"version": "V12b", "reportedAs": ["12"], "source": PAGE}
        with tempfile.TemporaryDirectory() as tmp:
            git = FakeGit()
            code = publish({"proposals": [proposal], "failures": [], "healthy": []},
                           git, TODAY, data_dir(tmp))
        self.assertEqual(code, 1)
        self.assertEqual(git.ran("git", "push"), [])
        self.assertIn(["git", "switch", "--force", "main"], git.commands)

    def test_a_failure_opens_an_issue(self):
        item = {"maker": "maker", "title": "Watcher: the maker firmware page could not be read",
                "reason": "no version found", "urls": [PAGE]}
        git = FakeGit()
        code = publish({"proposals": [], "failures": [item], "healthy": []}, git, TODAY)
        self.assertEqual(code, 1)
        [create] = git.ran("gh", "issue", "create")
        self.assertIn(item["title"], create)

    def test_a_repeated_failure_comments_on_the_open_issue(self):
        item = {"maker": "maker", "title": "Watcher: the maker firmware page could not be read",
                "reason": "no version found", "urls": [PAGE]}
        git = FakeGit(issues=[{"number": 7, "title": item["title"]},
                              {"number": 8, "title": item["title"] + " again"}])
        publish({"proposals": [], "failures": [item], "healthy": []}, git, TODAY)
        self.assertEqual(git.ran("gh", "issue", "create"), [])
        self.assertEqual(git.ran("gh", "issue", "comment")[0][3], "7")

    def test_a_clean_read_closes_the_open_issue(self):
        git = FakeGit(issues=[{"number": 7, "title": "Watcher: the maker firmware page could not be read"}])
        code = publish({"proposals": [], "failures": [], "healthy": ["maker"]}, git, TODAY)
        self.assertEqual(code, 0)
        self.assertEqual(git.ran("gh", "issue", "close")[0][3], "7")

    def test_apply_entry_puts_the_release_on_top(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = data_dir(tmp)
            apply_entry(folder / "maker.json", "maker-thing", {"version": "V13", "source": PAGE})
            text = (folder / "maker.json").read_text()
            self.assertEqual(text, catalogue.dump(json.loads(text)))
            versions = [r["version"] for r in json.loads(text)["models"][0]["releases"]]
            self.assertEqual(versions, ["V13", "V12", "V11"])
            with self.assertRaises(KeyError):
                apply_entry(folder / "maker.json", "nope", {"version": "1", "source": PAGE})


class FakeResponse:
    def __init__(self, body: bytes):
        self.body = body
        self.headers = email.message.Message()
        self.headers["Content-Type"] = "text/html; charset=utf-8"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, limit):
        return self.body[:limit]


class FakeOpener:
    """Answers each call with the next outcome: an exception to raise, or a body."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    def __call__(self, request, timeout):
        self.calls += 1
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return FakeResponse(outcome)


class FakeSocket:
    """Enough of a socket for http.client.HTTPResponse to read raw bytes."""

    def __init__(self, raw: bytes):
        self.raw = raw

    def makefile(self, mode):
        return io.BytesIO(self.raw)


def real_response(body: bytes, declared: int) -> http.client.HTTPResponse:
    head = (f"HTTP/1.1 200 OK\r\nContent-Length: {declared}\r\n"
            "Content-Type: text/html; charset=utf-8\r\n\r\n").encode()
    response = http.client.HTTPResponse(FakeSocket(head + body))
    response.begin()
    return response


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(PAGE, code, "status", email.message.Message(), None)


class FetchTest(unittest.TestCase):
    def fetch(self, *outcomes):
        opener = FakeOpener(*outcomes)
        waits: list[float] = []
        try:
            return fetch(PAGE, opener=opener, sleep=waits.append), opener.calls, waits
        except Exception as error:  # noqa: BLE001  handed back for the test to inspect
            return error, opener.calls, waits

    def test_a_clean_read_is_not_retried(self):
        self.assertEqual(self.fetch(b"<html>ok</html>"), ("<html>ok</html>", 1, []))

    def test_a_timeout_is_retried_after_a_wait(self):
        timed_out = urllib.error.URLError(TimeoutError("timed out"))
        self.assertEqual(self.fetch(timed_out, b"page"), ("page", 2, list(RETRY_DELAYS_SECONDS[:1])))

    def test_each_transient_error_is_retried(self):
        for error in [
            urllib.error.URLError(TimeoutError("timed out")),
            urllib.error.URLError(socket.gaierror("name resolution failed")),
            TimeoutError("read timed out"),
            ConnectionResetError("reset by peer"),
            http.client.RemoteDisconnected("closed"),
            http.client.IncompleteRead(b"half"),
            http.client.BadStatusLine("garbled"),
            http_error(500),
            http_error(502),
            http_error(503),
            http_error(504),
            http_error(429),
        ]:
            with self.subTest(error=repr(error)):
                self.assertEqual(self.fetch(error, b"page")[:2], ("page", 2))

    def test_a_page_that_keeps_failing_names_the_last_error_and_the_tries(self):
        timed_out = urllib.error.URLError(TimeoutError("timed out"))
        tries = len(RETRY_DELAYS_SECONDS) + 1
        error, calls, waits = self.fetch(*[timed_out] * tries)
        self.assertIsInstance(error, FetchError)
        self.assertIn("timed out", str(error))
        self.assertIn(f"tried {tries} times", str(error))
        self.assertEqual((calls, waits), (tries, list(RETRY_DELAYS_SECONDS)))

    def test_a_lasting_error_fails_at_once(self):
        for error in [
            http_error(404),
            http_error(403),
            http_error(501),
            http_error(505),
            urllib.error.URLError("unknown url type: hxxp"),
            urllib.error.URLError(ssl.SSLCertVerificationError("certificate has expired")),
            http.client.InvalidURL("nonnumeric port: 'abc'"),
            http.client.LineTooLong("header line"),
            http.client.UnknownProtocol("HTTP/9"),
        ]:
            with self.subTest(error=repr(error)):
                raised, calls, waits = self.fetch(error, b"page")
                self.assertIs(raised, error)
                self.assertEqual((calls, waits), (1, []))

    def test_a_retried_http_error_is_closed(self):
        busy = http_error(503)
        self.assertEqual(self.fetch(busy, b"page")[:2], ("page", 2))
        self.assertTrue(busy.fp.closed)

    def test_the_last_retried_http_error_is_closed_too(self):
        tries = len(RETRY_DELAYS_SECONDS) + 1
        busy = [http_error(503) for _ in range(tries)]
        raised, calls, _ = self.fetch(*busy)
        self.assertIsInstance(raised, FetchError)
        self.assertIs(raised.__cause__, busy[-1])
        self.assertTrue(all(error.fp.closed for error in busy))

    def test_the_watch_job_outlasts_every_page_retrying(self):
        from fwcat.parsers import WATCHERS

        workflow = (catalogue.ROOT / ".github" / "workflows" / "watch.yml").read_text()
        [minutes] = re.findall(r"timeout-minutes:\s*(\d+)", workflow)
        tries = len(RETRY_DELAYS_SECONDS) + 1
        # Each try is abandoned after TIMEOUT_SECONDS in all, so this bounds it.
        per_page = tries * TIMEOUT_SECONDS + sum(RETRY_DELAYS_SECONDS)
        pages = sum(len(w.urls) for w in WATCHERS)
        setup = 5 * 60
        self.assertGreaterEqual(int(minutes) * 60, pages * per_page + setup)

    def test_a_body_shorter_than_its_declared_length_is_retried(self):
        responses = [real_response(b"half", declared=10), real_response(b"whole page", declared=10)]
        calls = []

        def opener(request, timeout):
            calls.append(request)
            return responses[len(calls) - 1]

        waits: list[float] = []
        self.assertEqual(fetch(PAGE, opener=opener, sleep=waits.append), "whole page")
        self.assertEqual((len(calls), waits), (2, list(RETRY_DELAYS_SECONDS[:1])))

    def test_a_try_that_outlasts_its_deadline_is_abandoned_and_retried(self):
        release = threading.Event()
        self.addCleanup(release.set)
        calls = []

        def opener(request, timeout):
            calls.append(request)
            if len(calls) == 1:
                release.wait(10)  # a body trickling in, never done in time
            return FakeResponse(b"page")

        waits: list[float] = []
        text = fetch(PAGE, opener=opener, sleep=waits.append, attempt_seconds=0.05)
        self.assertEqual((text, len(calls), waits), ("page", 2, list(RETRY_DELAYS_SECONDS[:1])))

    def test_an_oversized_page_fails_at_once(self):
        raised, calls, waits = self.fetch(b"x" * (MAX_BYTES + 1), b"page")
        self.assertIsInstance(raised, ParseError)
        self.assertEqual((calls, waits), (1, []))

    def test_the_run_reports_a_page_that_kept_timing_out(self):
        timed_out = urllib.error.URLError(TimeoutError("timed out"))
        opener = FakeOpener(*[timed_out] * (len(RETRY_DELAYS_SECONDS) + 1))

        def fetcher(url):
            return fetch(url, opener=opener, sleep=lambda seconds: None)

        with tempfile.TemporaryDirectory() as tmp:
            plan = run([watcher(finds("V12"))], fetcher, data_dir(tmp), TODAY)
        [item] = plan.failures
        self.assertTrue(item["reason"].startswith("fetching failed: "))
        self.assertIn(f"tried {len(RETRY_DELAYS_SECONDS) + 1} times", item["reason"])


if __name__ == "__main__":
    unittest.main()
