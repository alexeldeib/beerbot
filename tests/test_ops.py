"""ops monitor: probing, failure grouping, and issue filing (no network)."""

import json
from datetime import UTC, datetime, timedelta

import httpx

from scripts import ops

CLIENT = httpx.Client  # The real one, while run_main() patches it.


def client(routes: dict, calls: list | None = None) -> httpx.Client:
    def respond(request):
        if calls is not None:
            calls.append((request.method, request.url.path, request.content))
        status = routes.get((request.method, request.url.path), 200)
        return httpx.Response(status, json={"number": 99, "body": "", "state": "open"})

    return httpx.Client(base_url="https://x.test", transport=httpx.MockTransport(respond))


def test_probe_tolerates_a_blip_and_reports_a_lasting_problem():
    assert ops.probe(client({}), pause=0) is None
    down = client({("GET", "/ready"): 503})
    assert "/ready is failing" in ops.probe(down, attempts=2, pause=0)
    flaky = iter([503, 200])

    def respond(request):
        return httpx.Response(next(flaky) if request.url.path == "/health" else 200)

    recovering = httpx.Client(base_url="https://x.test", transport=httpx.MockTransport(respond))
    assert ops.probe(recovering, pause=0) is None


def test_failures_group_by_class_and_skip_what_issues_already_mention():
    status = {
        "failed_executions": [
            {"id": 9, "error_code": "ValueError", "attempts": 3, "created_at": "t"},
            {"id": 8, "error_code": "ValueError", "attempts": 3, "created_at": "t"},
            {"id": 7, "error_code": "TimeoutError", "attempts": 3, "created_at": "t"},
        ],
        "deliveries_needing_attention": [
            {"id": 5, "state": "uncertain", "error_code": "ReadTimeout", "created_at": "t"}
        ],
    }
    issues = [{"body": "<!-- ops:seen=inbox-8 --><!-- ops:seen=outbox-5 -->"}]
    groups = ops.new_failures(status, issues)
    assert {k: [r["id"] for r in v] for k, v in groups.items()} == {
        "failed:ValueError": [9],
        "failed:TimeoutError": [7],
    }
    title, text, labels = ops.describe("failed:ValueError", groups["failed:ValueError"])
    assert labels == ops.INCIDENT and "<!-- ops:seen=inbox-9 -->" in text
    # Every class goes to beerdev first; it hands non-code causes to the owner's inbox.
    assert ops.describe("failed:TimeoutError", groups["failed:TimeoutError"])[2] == ops.INCIDENT
    stuck = [{"id": 5, "state": "uncertain", "error_code": "ReadTimeout", "seen": "outbox-5"}]
    assert ops.describe("delivery", stuck)[2] == ops.NEEDS_OWNER


def test_report_appends_to_a_live_issue_and_otherwise_opens_one():
    batch = ("Messages failing with ValueError", "- inbox 9\n<!-- ops:seen=inbox-9 -->", ["ops"])
    key = "<!-- ops:key=failed:ValueError -->"
    old = (datetime.now(UTC) - timedelta(days=30)).isoformat()
    recent = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    for issues, expected in [
        ([{"number": 4, "state": "open", "body": key}], ["PATCH", "POST"]),
        ([{"number": 4, "state": "closed", "closed_at": recent, "body": key}], ["PATCH", "POST"]),
        ([{"number": 4, "state": "closed", "closed_at": old, "body": key}], ["POST"]),
        ([], ["POST"]),
    ]:
        calls = []
        ops.report(client({}, calls), "o/r", issues, "failed:ValueError", batch)
        assert [method for method, _, _ in calls] == expected
        if expected == ["POST"]:
            assert calls[0][1] == "/repos/o/r/issues"
            assert json.loads(calls[0][2])["body"].startswith(key)
            assert issues[-1]["number"] == 99  # Later batches in the same run append to it.
        else:
            assert calls[0][1] == "/repos/o/r/issues/4" and "inbox-9" in issues[0]["body"]


def test_a_failure_back_soon_after_closing_reopens_for_the_owner():
    batch = ("Messages failing with ValueError", "- inbox 9", ops.INCIDENT)
    recent = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    shipped = {
        "number": 4,
        "state": "closed",
        "closed_at": recent,
        "labels": [{"name": name} for name in ops.INCIDENT],
        "body": "<!-- ops:key=failed:ValueError -->",
    }
    calls = []
    ops.report(client({}, calls), "o/r", [shipped], "failed:ValueError", batch)
    update, comment = (json.loads(body) for _, _, body in calls)
    # A fix that didn't hold goes to a person: no `beerdev`, so no new build loops on it.
    assert update["state"] == "open" and update["labels"] == ["bug", "inbox", "ops"]
    assert comment["body"].startswith("Back within a week: the fix didn't hold")
    calls.clear()
    ops.report(client({}, calls), "o/r", [shipped], "failed:ValueError", batch)
    assert "state" not in json.loads(calls[0][2])  # Open now: later batches just append.


def test_new_beerdev_tickets_start_a_build_and_deploy_failures_trip_a_breaker():
    fake = FakeGitHub()
    github, issues = fake.client(), []
    ops.report(github, "o/r", issues, "failed:KeyError", ("t", "x", ops.INCIDENT))
    ops.report(github, "o/r", issues, "failed:KeyError", ("t", "y", ops.INCIDENT))  # Appends.
    ops.report(github, "o/r", issues, "delivery", ("t", "z", ops.NEEDS_OWNER))
    assert fake.dispatched == ["beerdev-build.yml"]  # Once, for the one new beerdev ticket.

    now = datetime.now(UTC)

    def filed(hours_ago):
        at = (now - timedelta(hours=hours_ago)).isoformat()
        return {"body": "<!-- ops:key=deploy:abc1234 -->\nx", "created_at": at}

    assert ops.deploy_labels([filed(2), filed(30)], now) == ops.INCIDENT
    # Two deploy failures today: beerdev's fixes aren't deploying, so the owner gets the third.
    assert ops.deploy_labels([filed(2), filed(20)], now) == [*ops.NEEDS_OWNER, "bug"]


def test_diagnose_reports_what_the_workers_last_saw():
    def workers(payload):
        respond = lambda _: httpx.Response(200, json=payload)  # noqa: E731
        return httpx.Client(base_url="https://x.test", transport=httpx.MockTransport(respond))

    error = {"at": "01:31", "detail": "InvalidCachedStatementError at delivery.py:126 execute_one"}
    status = {"failed": {"execution": True}, "last_error": {"execution": error, "delivery": None}}
    text = ops.diagnose(ops.worker_status(workers(status), {}))
    assert "execution worker (failing)" in text and "InvalidCachedStatementError" in text
    assert ops.diagnose(ops.worker_status(workers({"last_error": {}}), {})) == (
        "Workers report no errors."
    )
    down = httpx.Client(
        base_url="https://x.test", transport=httpx.MockTransport(lambda _: httpx.Response(503))
    )
    assert ops.diagnose(ops.worker_status(down, {})).startswith("Worker status unavailable")


def test_symptoms_are_what_users_feel(monkeypatch):
    healthy = httpx.Client(
        base_url="https://x.test", transport=httpx.MockTransport(lambda _: httpx.Response(200))
    )
    assert ops.symptoms(healthy, {"oldest_unprocessed_seconds": 60}) == []
    stuck = {"oldest_unprocessed_seconds": 420, "oldest_undelivered_seconds": 900}
    assert ops.symptoms(healthy, stuck) == [
        "a message has waited 7 min to be answered",
        "a reply has waited 15 min to be posted",
    ]
    monkeypatch.setattr(ops.time, "sleep", lambda _: None)
    down = httpx.Client(
        base_url="https://x.test", transport=httpx.MockTransport(lambda _: httpx.Response(503))
    )
    assert ops.symptoms(down, {}) == ["/health is failing: the app is down or crashing"]


def test_blame_names_failing_dependencies_only():
    def workers(detail):
        return {"last_error": {"execution": {"at": "x", "detail": detail}}}

    db, model = "the database", "the model provider"
    for detail, expected in [
        ("asyncpg.exceptions.ConnectionDoesNotExistError at delivery.py:170 execute_one", db),
        ("asyncpg.exceptions.AdminShutdownError at delivery.py:170 execute_one", db),
        ("ConnectionRefusedError at database.py:40 get_pool", db),  # Before module names.
        (
            "google.genai.errors.ServerError 503 at agent.py:458 process_message"
            " <- delivery.py:231 execute_one",
            model,
        ),
        ("google.genai.errors.ClientError 429 at model_runtime.py:180 next_turn", model),
        ("openai.InternalServerError 500 at model_runtime.py:240 next_turn", model),
        ("ServerError at model_runtime.py:180 next_turn", model),  # Before module names.
        # This repo's bugs, which a rollback can undo:
        ("asyncpg.exceptions.UndefinedColumnError at repositories.py:88 get_stats", None),
        ("google.genai.errors.ClientError 400 at model_runtime.py:180 next_turn", None),
        ("KeyError at agent.py:429 process_message", None),  # A line number, not a status.
        ("KeyError at tools.py:88 log_drinks", None),
    ]:
        assert ops.blame(workers(detail)) == expected, detail
    assert ops.blame({}) is None


def run(minutes_ago=1, status="completed", conclusion="success", event="push", repo="o/r", id=1):
    """A workflow run as GitHub lists it."""
    at = (datetime.now(UTC) - timedelta(minutes=minutes_ago)).isoformat()
    return {
        "id": id,
        "status": status,
        "conclusion": conclusion if status == "completed" else None,
        "event": event,
        "head_sha": "abcdef1234",
        "head_branch": "main",
        "head_repository": {"full_name": repo},
        "html_url": f"https://g/o/r/actions/runs/{id}",
        "created_at": at,
        "run_started_at": at,
        "updated_at": at,
    }


class FakeGitHub:
    """Enough of the GitHub API for ops: workflow runs (newest first), issues, dispatches."""

    def __init__(self, ci=(), rollbacks=(), issues=()):
        self.calls, self.created, self.dispatched = [], [], []
        self.runs = {"ci.yml": list(ci), "rollback.yml": list(rollbacks)}
        self.issues = list(issues)

    def transport(self):
        def respond(request):
            path, method = request.url.path, request.method
            body = json.loads(request.content or "null")
            self.calls.append((method, path, body))
            if path.endswith("/runs"):
                found = self.runs[path.split("/")[-2]]
                if status := request.url.params.get("status"):
                    found = [r for r in found if status in (r["status"], r["conclusion"])]
                return httpx.Response(200, json={"workflow_runs": found})
            if "/actions/runs/" in path:  # One run, or its jobs.
                run_id = int(path.split("/actions/runs/")[1].split("/")[0])
                if path.endswith("/jobs"):
                    return httpx.Response(200, json={"jobs": []})
                every = [run for found in self.runs.values() for run in found]
                return httpx.Response(200, json=next(r for r in every if r["id"] == run_id))
            if path.endswith("/pulls"):
                return httpx.Response(200, json=[])
            if path.endswith("/dispatches"):
                self.dispatched.append(path.split("/")[-2])
                return httpx.Response(204)
            if method == "GET" and path.endswith("/issues"):
                return httpx.Response(200, json=self.issues)
            if method == "POST" and path.endswith("/issues"):
                self.created.append(body)
                number = 100 + len(self.created)
                issue = {
                    "number": number,
                    "html_url": f"https://g/{number}",
                    "body": body["body"],
                    "state": "open",
                    "labels": [{"name": name} for name in body.get("labels", [])],
                    "created_at": datetime.now(UTC).isoformat(),
                }
                self.issues.append(issue)
                return httpx.Response(201, json=issue)
            return httpx.Response(200, json={})

        return httpx.MockTransport(respond)

    def client(self):
        return httpx.Client(base_url="https://x.test", transport=self.transport())


def run_main(monkeypatch, fake, app, **env):
    """ops.main() against a fake GitHub and an app that answers with `app(request)`."""
    transports = {"https://api.github.com": fake.transport(), ops.APP: httpx.MockTransport(app)}

    def connect(base_url, **_):
        return CLIENT(base_url=base_url, transport=transports[base_url])

    monkeypatch.setattr(ops.httpx, "Client", connect)
    monkeypatch.setattr(ops.time, "sleep", lambda _: None)
    pages = []
    monkeypatch.setattr(ops, "page", pages.append)
    for key in ("CI_RUN_ID", "REASON", "DAILY"):
        monkeypatch.delenv(key, raising=False)
    env = {"GITHUB_REPOSITORY": "o/r", "GH_TOKEN": "t", "OPS_TOKEN": "o", **env}
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    ops.main()
    return pages


def test_ops_only_reads_the_app(monkeypatch):
    # No wakes and no restarts: a failed worker retries within a minute by itself.
    seen = []

    def app(request):
        seen.append(request.method)
        if request.url.path == "/ready":
            return httpx.Response(503)
        workers = {"failed": {"execution": True}, "last_error": {}}
        return httpx.Response(200, json=workers)

    pages = run_main(monkeypatch, FakeGitHub(), app)
    assert set(seen) == {"GET"} and len(pages) == 1  # Paged once, and changed nothing.


def test_the_daily_sweep_files_failures_and_spend_without_probing(monkeypatch):
    seen = []
    spend = {"month": "2026-11", "usd": 1.0, "projected_usd": 2.0, "budget_usd": 5.0}
    status = {"failed_executions": [{"id": 3, "error_code": "KeyError", "attempts": 3}]}

    def app(request):
        seen.append(request.url.path)
        return httpx.Response(200, json=spend if request.url.path == "/admin/usage" else status)

    fake = FakeGitHub()
    pages = run_main(monkeypatch, fake, app, DAILY="true")
    assert seen == ["/admin/messages/status", "/admin/usage"] and pages == []  # No probes.
    assert [issue["title"] for issue in fake.created] == ["Messages failing with KeyError"]


def test_each_check_reports_a_ci_failure_whose_own_check_was_dropped(monkeypatch):
    def app(request):
        return httpx.Response(200, json={"git_sha": "abcdef1234"})

    fake = FakeGitHub(ci=[run(3, conclusion="failure", id=42), run(30, id=41)])
    run_main(monkeypatch, fake, app)  # A */5 check: no workflow_run event reached ops.
    assert [issue["title"] for issue in fake.created] == ["Deploy failed at abcdef1"]
    assert "/actions/runs/42)" in fake.created[0]["body"]
    run_main(monkeypatch, fake, app)
    run_main(monkeypatch, fake, app, CI_RUN_ID="42")  # Its own check, arriving late.
    assert len(fake.created) == 1  # Filed once.
    # A fork PR can name its branch main; its log is attacker-controlled: never reaches beerdev.
    fake = FakeGitHub(ci=[run(3, conclusion="failure", event="pull_request", repo="evil/r")])
    run_main(monkeypatch, fake, app)
    assert fake.created == []


def incident_run(monkeypatch, fake, found, workers=None, issues=None):
    pages = []
    monkeypatch.setattr(ops, "page", pages.append)
    issues = issues if issues is not None else []
    line = ops.handle_incident(fake.client(), "o/r", issues, found, workers or {})
    return line, pages


def test_breakage_right_after_a_deploy_rolls_it_back_and_pages(monkeypatch):
    fake = FakeGitHub(ci=[run(12)])
    line, pages = incident_run(monkeypatch, fake, ["/ready is failing"])
    assert fake.dispatched == ["rollback.yml"] and line.startswith("Opened an incident")
    incident = fake.created[0]
    assert incident["labels"] == ops.INCIDENT_LABELS and incident["assignees"] == ["o"]
    assert ops.ROLLED_BACK in incident["body"]
    assert len(pages) == 1 and pages[0].startswith(
        "🚨 Beerius: /ready is failing. Rolling back abcdef1"
    )


def test_without_a_recent_deploy_ops_never_restarts_it_pages(monkeypatch):
    dependency = {"last_error": {"execution": {"at": "x", "detail": "ServerError at model.py:1"}}}
    for workers, expected in [
        (dependency, "Waiting: the model provider is failing"),
        ({}, "No safe automatic fix: this needs you."),
    ]:
        fake = FakeGitHub(ci=[run(300)])
        _, pages = incident_run(monkeypatch, fake, ["/ready is failing"], workers)
        assert fake.dispatched == [] and expected in pages[0]


def test_a_deploy_is_rolled_back_at_most_once_and_never_for_an_outage(monkeypatch):
    database = {"execution": {"at": "x", "detail": "asyncpg.exceptions.CannotConnectNowError at"}}
    for fake, workers, expected in [
        # The database is down: the release that just deployed is fine, and stays.
        (FakeGitHub(ci=[run(12)]), {"last_error": database}, "Waiting: the database"),
        # It was already rolled back once (by ops or by hand): the owner decides what's next.
        (FakeGitHub(ci=[run(30)], rollbacks=[run(20)]), {}, "A rollback already ran since"),
        # CI rolled its own deploy back and failed the run: what runs is the release before it.
        (FakeGitHub(ci=[run(10, conclusion="failure"), run(40)]), {}, "No safe automatic fix"),
        # A fork's "main" never counts as a deploy.
        (FakeGitHub(ci=[run(5, event="pull_request", repo="evil/r")]), {}, "No safe automatic"),
    ]:
        _, pages = incident_run(monkeypatch, fake, ["/ready is failing"], workers)
        assert fake.dispatched == [] and expected in pages[0], expected
    fake = FakeGitHub(ci=[run(5, event="pull_request", repo="evil/r"), run(15)])
    incident_run(monkeypatch, fake, ["/ready is failing"])
    assert fake.dispatched == ["rollback.yml"]  # Past the fork's run to this repo's deploy.


def test_an_open_incident_pages_once_and_resolves_with_a_follow_up(monkeypatch):
    opened = (datetime.now(UTC) - timedelta(minutes=12)).isoformat()
    incident = {
        "number": 7,
        "state": "open",
        "title": "Incident: /ready is failing",
        "html_url": "https://g/7",
        "created_at": opened,
        "body": f"{ops.INCIDENT_MARKER} ... {ops.ROLLED_BACK}",
    }
    fake = FakeGitHub(ci=[run(5)])  # A fix landed: never roll it back mid-incident.
    line, pages = incident_run(monkeypatch, fake, ["/ready is failing"], issues=[incident])
    assert pages == [] and fake.dispatched == [] and "still open" in line

    fake = FakeGitHub()
    line, pages = incident_run(monkeypatch, fake, [], issues=[incident])
    assert pages == ["✅ Resolved after 12 min (rolled back). https://g/7"]
    assert ("PATCH", "/repos/o/r/issues/7", {"state": "closed"}) in fake.calls
    follow_up = fake.created[0]
    assert follow_up["title"] == "Root cause: Incident: /ready is failing"
    assert follow_up["labels"] == ops.INCIDENT  # The SWE (beerdev) takes it from here.


def test_a_resolved_incident_in_this_repos_code_gets_a_root_cause_ticket(monkeypatch):
    opened = (datetime.now(UTC) - timedelta(minutes=9)).isoformat()
    for diagnosis, tickets in [
        ("- execution worker, last error: `KeyError at delivery.py:126 execute_one`", 1),
        ("Workers report no errors.", 0),
    ]:
        incident = {
            "number": 7,
            "state": "open",
            "title": "Incident: /ready is failing",
            "html_url": "https://g/7",
            "created_at": opened,
            "body": f"{ops.INCIDENT_MARKER}\n{diagnosis}",
        }
        fake = FakeGitHub()
        incident_run(monkeypatch, fake, [], issues=[incident])
        assert len(fake.created) == tickets, diagnosis


def test_ops_waits_while_production_is_changing(monkeypatch):
    fake = FakeGitHub(ci=[run(1, status="in_progress"), run(3)])
    line, pages = incident_run(monkeypatch, fake, ["/health is failing"])
    assert pages == [] and fake.created == [] and "checking again next run" in line
    # Queued behind an approval for 45 minutes is stuck, not a deploy: ops stops waiting.
    fake = FakeGitHub(ci=[run(45, status="queued"), run(300)])
    line, pages = incident_run(monkeypatch, fake, ["/health is failing"])
    assert line.startswith("Opened an incident") and len(pages) == 1


def test_a_failed_rollback_pages_once_and_ack_silences_an_incident(monkeypatch):
    opened = (datetime.now(UTC) - timedelta(minutes=12)).isoformat()

    def incident(*labels):
        return {
            "number": 7,
            "state": "open",
            "title": "Incident: /ready is failing",
            "html_url": "https://g/7",
            "created_at": opened,
            "labels": [{"name": name} for name in labels],
            "body": f"{ops.INCIDENT_MARKER} ... {ops.ROLLED_BACK}",
        }

    # The second failure finished before this incident opened: someone else's, never paged.
    rollbacks = [run(2, conclusion="failure", id=9), run(30, conclusion="failure", id=8)]
    live = incident()
    _, pages = incident_run(monkeypatch, FakeGitHub(rollbacks=rollbacks), ["down"], issues=[live])
    assert len(pages) == 1 and pages[0].startswith("🚨 The rollback failed")
    assert "https://g/o/r/actions/runs/9" in pages[0]
    _, pages = incident_run(monkeypatch, FakeGitHub(rollbacks=rollbacks), ["down"], issues=[live])
    assert pages == []  # Once.

    quiet = incident("ack")
    _, pages = incident_run(monkeypatch, FakeGitHub(rollbacks=rollbacks), ["down"], issues=[quiet])
    assert pages == [] and "ops:seen=rollback-9" in quiet["body"]  # Recorded, not paged.
    fake = FakeGitHub()
    _, pages = incident_run(monkeypatch, fake, [], issues=[quiet])
    assert pages == [] and ("PATCH", "/repos/o/r/issues/7", {"state": "closed"}) in fake.calls
    assert fake.created[0]["title"] == "Root cause: Incident: /ready is failing"


def test_expiring_credentials_get_one_inbox_issue_each():
    fake = FakeGitHub()
    issues = []
    due = ops.check_expiry(fake.client(), "o/r", issues, datetime(2027, 11, 1).date())
    assert len(due) == 4 and len(fake.created) == 4
    assert "CLAUDE_CODE_OAUTH_TOKEN (GitHub)" in due  # Due 2027-11-07, set a year before.
    assert all(issue["labels"] == ops.NEEDS_OWNER for issue in fake.created)
    assert ops.check_expiry(fake.client(), "o/r", issues, datetime(2027, 1, 1).date()) == []


def test_deploy_failure_names_the_step_the_log_and_the_pr():
    routes = {
        "/repos/o/r/actions/runs/1": {
            "head_sha": "abc1234def",
            "html_url": "u",
            "conclusion": "failure",
            "head_branch": "main",
            "event": "push",
            "head_repository": {"full_name": "o/r"},
        },
        "/repos/o/r/actions/runs/1/jobs": {
            "jobs": [
                {"id": 8, "name": "test", "conclusion": "success", "steps": []},
                {
                    "id": 7,
                    "name": "Deploy production",
                    "conclusion": "failure",
                    "steps": [{"name": "Verify production health", "conclusion": "failure"}],
                },
            ]
        },
        "/repos/o/r/commits/abc1234def/pulls": [{"number": 28}],
    }

    def respond(request):
        if request.url.path == "/repos/o/r/actions/jobs/7/logs":
            log = "setup\n##[group]Run curl /ready\n\x1b[31mcurl: (28) timed out\x1b[0m\n"
            log += (
                "##[error]Process completed with exit code 28.\nPost job cleanup.\nRemoving creds"
            )
            return httpx.Response(200, text=log)
        return httpx.Response(200, json=routes[request.url.path])

    github = httpx.Client(base_url="https://x.test", transport=httpx.MockTransport(respond))
    key, text = ops.deploy_failure(github, "o/r", "1")
    assert key == "deploy:abc1234" and "#28" in text
    assert "**Deploy production** failed at Verify production health" in text
    assert "Run curl /ready" in text and "curl: (28) timed out" in text and "\x1b" not in text
    assert "##[error]" in text and "Removing creds" not in text  # Cleanup noise is dropped.
    # A fork's run (it can name its branch main) or a PR's never reaches beerdev, whoever asks.
    for spoof in ({"head_repository": {"full_name": "fork/r"}}, {"event": "pull_request"}):
        routes["/repos/o/r/actions/runs/1"] = routes["/repos/o/r/actions/runs/1"] | spoof
        assert ops.deploy_failure(github, "o/r", "1") is None
        routes["/repos/o/r/actions/runs/1"] |= {
            "event": "push",
            "head_repository": {"full_name": "o/r"},
        }


def test_failure_excerpt_keeps_the_step_header_when_output_is_long():
    lines = ["noise"] * 5 + ["##[group]Run curl /health"] + ["503"] * 100 + ["##[error]exit 22"]
    excerpt = ops.failure_excerpt(lines, limit=10)
    assert excerpt[0] == "##[group]Run curl /health" and excerpt[1] == "..."
    assert excerpt[-1] == "##[error]exit 22" and len(excerpt) == 12
    assert ops.failure_excerpt(["a", "b", "c"], limit=2) == ["b", "c"]  # No marker: plain tail.


def test_spend_over_budget_files_one_inbox_issue_a_month():
    spend = {
        "month": "2026-11",
        "usd": 6.1,
        "projected_usd": 7.4,
        "budget_usd": 5.0,
        "over_budget": True,
        "by_source": {"beerius": {"usd": 5.9, "calls": 330}, "beerdev": {"usd": 0.2, "calls": 4}},
    }
    app = httpx.Client(
        base_url="https://x.test",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=spend)),
    )
    posted = []

    def github_respond(request):
        posted.append(json.loads(request.content))
        return httpx.Response(201, json={"number": 50})

    github = httpx.Client(base_url="https://x.test", transport=httpx.MockTransport(github_respond))
    issues = []
    line = ops.check_spend(github, "o/r", issues, app, {})
    assert line.startswith("model spend $6.10 so far in 2026-11, $7.40 projected, budget $5.00")
    assert len(posted) == 1 and posted[0]["labels"] == ops.NEEDS_OWNER
    assert "beerius $5.90 (330 calls)" in posted[0]["body"]
    issues.append({"body": posted[0]["body"], "state": "closed"})  # Even once closed:
    ops.check_spend(github, "o/r", issues, app, {})
    assert len(posted) == 1  # one issue per month, not one per day.
    spend["over_budget"] = False
    ops.check_spend(github, "o/r", [], app, {})
    assert len(posted) == 1


def test_a_price_change_of_the_bots_model_gets_one_inbox_issue():
    change = {"model": "gemini-3.6-flash", "on": "2027-01-01", "input": 1.5, "output": 7.5}
    spend = {"month": "2026-12", "usd": 1.0, "projected_usd": 2.0, "budget_usd": 5.0}
    spend["price_changes"] = [change]
    app = httpx.Client(
        base_url="https://x.test",
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=spend)),
    )
    fake = FakeGitHub()
    ops.check_spend(fake.client(), "o/r", fake.issues, app, {})
    ops.check_spend(fake.client(), "o/r", fake.issues, app, {})  # The next day's sweep.
    assert [issue["title"] for issue in fake.created] == [
        "Model price changes on 2027-01-01: gemini-3.6-flash"
    ]
    issue = fake.created[0]
    assert issue["labels"] == ops.NEEDS_OWNER
    assert "$1.50 input and $7.50 output per 1M tokens" in issue["body"]
    assert '"beerdev, what should we switch to?"' in issue["body"]
    change["on"] = "2027-02-01"  # A later change: an issue of its own.
    ops.check_spend(fake.client(), "o/r", fake.issues, app, {})
    assert len(fake.created) == 2
