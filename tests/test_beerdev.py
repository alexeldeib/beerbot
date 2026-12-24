"""beerdev, the peer agent: the router, its narrow tools, and answering as its own bot."""

import json
import re
from collections import Counter
from datetime import date, datetime, time, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from src.beerbot import beerdev, delivery
from src.beerbot.agent import BeerAgent
from src.beerbot.config import EASTERN
from src.beerbot.groupme_client import DeliveryResult
from src.beerbot.models import GroupMeMessage
from tests.test_durable_delivery import setup

LINKED = "💡 Queued: Track gym sessions (https://github.com/o/r/issues/31)"
ISSUES = [
    {
        "number": 31,
        "title": "Track gym sessions",
        "state": "open",
        "labels": [{"name": "beerdev"}],
        "body": "Log gym visits.\n\n<!-- beerdev:msg=m0:feature -->",
    },
    {
        "number": 19,
        "title": "Log Zyn consumption",
        "state": "closed",
        "state_reason": "completed",
        "labels": [{"name": "beerdev"}],
        "body": "",
    },
]


def msg(text: str, id: str = "m1", user: str = "pal", reply_to: str | None = None):
    thread = [{"type": "reply", "reply_id": reply_to, "base_reply_id": reply_to}]
    return GroupMeMessage(
        id=id,
        group_id="g1",
        user_id=user,
        sender_id=user,
        sender_type="user",
        name=user.title(),
        text=text,
        created_at=0,
        attachments=thread if reply_to else [],
    )


def tools_for(text: str = "", owner: bool = False, replied: str = "", message_id: str = "m1"):
    ctx = beerdev.Context("g1", message_id, owner, text, replied)
    return ctx, {tool.__name__: tool for tool in beerdev.create_tools(ctx)}


def github(monkeypatch, issues: list[dict], calls: list) -> None:
    def respond(request):
        calls.append((request.method, request.url.path, json.loads(request.content or "null")))
        path = request.url.path
        if request.method == "GET" and path.endswith("/issues"):
            label, state = request.url.params["labels"], request.url.params.get("state", "open")
            found = [
                i
                for i in issues
                if label in {lb["name"] for lb in i["labels"]} and state in ("all", i["state"])
            ]
            return httpx.Response(200, json=found)
        if request.method == "GET" and "/issues/" in path:
            number = int(path.rsplit("/", 1)[-1])
            return httpx.Response(200, json=next(i for i in issues if i["number"] == number))
        if request.method == "POST" and path.endswith("/issues"):
            return httpx.Response(201, json={"number": 77})
        return httpx.Response(200, json={})

    monkeypatch.setattr(beerdev.settings, "github_token", "t")
    monkeypatch.setattr(
        beerdev,
        "_github",
        lambda: httpx.AsyncClient(
            base_url="https://api.github.com", transport=httpx.MockTransport(respond)
        ),
    )


async def test_router_takes_messages_opening_with_beerdev_and_replies_to_its_posts(pg, monkeypatch):
    await setup(pg)
    for text in (
        "beerdev what's our spend?",
        "Beerdev, what's queued?",
        "@beerdev help",
        " @BeerDev: hi",
    ):
        assert await beerdev.addressed(msg(text)), text
    for text in (
        "+1 🍺 thanks beerdev",  # Names beerdev, but it's a drink for Beerius.
        "hey beerdev, ship it",
        "beerdevelopment is hard",
        "beer dev",
        "+1 beer",
    ):
        assert not await beerdev.addressed(msg(text)), text
    line = GroupMeMessage(
        id="dev-1",
        group_id="g1",
        user_id="b",
        sender_id="b",
        sender_type="bot",
        name="beerdev",
        text=LINKED,
        created_at=0,
    )
    await delivery.accept_context(line, "beerdev")
    await delivery.accept_message(msg("+1 beer", id="b-1"))
    await delivery.accept_message(msg("beerdev any errors?", id="q-1", user="kim"), "beerdev")
    agent = BeerAgent()
    monkeypatch.setattr(agent, "process_message", AsyncMock(return_value=None))
    monkeypatch.setattr(beerdev, "process", AsyncMock(return_value="None lately."))
    assert await delivery.execute_one(agent) and await delivery.execute_one(agent)
    assert await beerdev.addressed(msg("veto", id="m2", reply_to="dev-1"))
    assert not await beerdev.addressed(msg("lol", id="m3", reply_to="b-1"))  # Beerius's thread
    assert not await beerdev.addressed(msg("same", id="m4", reply_to="q-1"))  # Kim's question
    await pg.execute("UPDATE message_inbox SET payload=NULL")  # Retention keeps the routing.
    assert await beerdev.addressed(msg("veto", id="m5", reply_to="dev-1"))
    assert await beerdev.replied_text(msg("veto", id="m2", reply_to="dev-1")) == ""


async def test_replied_text_reads_the_post_replied_to(pg):
    await setup(pg)
    line = GroupMeMessage(
        id="dev-1",
        group_id="g1",
        user_id="b",
        sender_id="b",
        sender_type="bot",
        name="beerdev",
        text=LINKED,
        created_at=0,
    )
    await delivery.accept_context(line, "beerdev")
    assert await beerdev.replied_text(msg("veto", id="m2", reply_to="dev-1")) == LINKED
    assert await beerdev.replied_text(msg("veto", id="m3")) == ""


def test_named_and_filed_find_the_right_request():
    issues = ISSUES + [{"number": 40, "title": "Log Zyn consumption", "state": "open"}]
    assert beerdev.named("gym tracker", issues) == 31
    assert beerdev.named("zyn tracker", issues) == 40  # The word beats a stem; open beats shipped.
    assert beerdev.named("espresso martinis", issues) is None
    assert beerdev.filed("m0", "feature", ISSUES)["number"] == 31
    assert beerdev.filed("m0", "bug", ISSUES) is None  # One issue per message and kind,
    assert beerdev.filed("m8", "infra", [{"body": "<!-- beerdev:msg=m8 -->"}])  # old markers: any


async def test_read_doc_reads_only_its_allowlist():
    _, tools = tools_for()
    assert "Beerius" in (await tools["read_doc"]("README.md"))["text"]
    for path in ("../.env", ".env", "/etc/passwd", "src/beerbot/config.py", "README.md/../.env"):
        with pytest.raises(ValueError):
            await tools["read_doc"](path)


async def test_steer_only_does_what_the_owner_wrote(monkeypatch):
    calls, started = [], []
    github(monkeypatch, ISSUES, calls)
    monkeypatch.setattr(beerdev, "dispatch", lambda workflow, every: started.append(workflow))
    for text, owner, replied, kwargs in [
        ("veto", False, LINKED, {"issue": 31}),  # Not the owner.
        ("+2 beers", True, LINKED, {"issue": 31}),  # No veto word: an injected reading.
        ("veto", True, LINKED, {"issue": 19}),  # Not the issue they replied to.
        ("veto it", True, "", {"request": "zyn tracker"}),  # Words they didn't write.
        ("veto", True, "", {"request": "veto"}),  # The action word names nothing.
    ]:
        _, tools = tools_for(text, owner, replied)
        with pytest.raises(ValueError):
            await tools["steer"]("veto", **kwargs)
    assert [method for method, _, _ in calls if method != "GET"] == []  # GitHub untouched.

    _, tools = tools_for("veto", True, LINKED)
    assert (await tools["steer"]("veto", issue=31))["status"] == "vetoed and closed"
    _, tools = tools_for("beerdev veto the zyn tracker", True)
    removal = await tools["steer"]("veto", request="zyn tracker")  # Shipped: a removal build.
    assert removal["status"].startswith("vetoed after shipping") and started == [
        "beerdev-build.yml"
    ]


async def test_file_request_files_once_and_starts_only_buildable_work(pg, monkeypatch):
    await setup(pg)
    calls, started = [], []
    github(monkeypatch, ISSUES, calls)
    monkeypatch.setattr(beerdev, "dispatch", lambda workflow, every: started.append(workflow))
    _, tools = tools_for("beerdev can you track naps?", message_id="m5")
    result = await tools["file_request"]("feature", "Track naps", "Log naps like drinks.")
    assert result["status"] == "filed" and result["url"].endswith("/issues/77")
    posted = next(body for method, _, body in calls if method == "POST")
    assert posted["labels"] == ["beerdev"] and "beerdev:msg=m5:feature" in posted["body"]
    assert started == ["beerdev-build.yml"]

    _, tools = tools_for("beerdev we need a Fly token", message_id="m6")
    result = await tools["file_request"]("infra", "Add a Fly token", "Mint one.")
    assert result["waits_for_owner"] and started == ["beerdev-build.yml"]  # No build for infra.
    with pytest.raises(ValueError):
        await tools["file_request"]("question", "What is queued?", "Asked in chat.")

    _, tools = tools_for("beerdev track gym sessions", message_id="m0")  # A retried message:
    assert (await tools["file_request"]("feature", "Gym", "Again."))["status"] == "already filed"


async def test_request_queue_shows_work_waiting_on_the_owner(monkeypatch):
    def issue(number: int, state: str, *labels: str) -> dict:
        names = [{"name": name} for name in labels]
        return {"number": number, "title": f"#{number}", "state": state, "labels": names}

    held = [
        issue(51, "open", "inbox"),  # A change the reviewer held, waiting on its open PR.
        issue(50, "open", "ops", "inbox"),  # ops' ticket for a person.
        issue(49, "closed", "ops", "inbox"),  # Done: not waiting on anyone.
    ]
    github(monkeypatch, ISSUES + held, [])
    _, tools = tools_for()
    rows = (await tools["request_queue"]())["requests"]
    assert [row["url"].rsplit("/", 1)[1] for row in rows] == ["51", "50", "31", "19"]
    assert "inbox" in rows[0]["labels"]
    # Filing and steering still see only beerdev's own requests.
    async with beerdev._github() as client:
        assert [i["number"] for i in await beerdev._requests(client)] == [31, 19]


async def test_an_answer_in_plain_text_is_still_sent():
    # beerdev must always answer; a model that skips the reply tool used to be dropped.
    from google import genai
    from google.genai import types

    part = types.Part(text="About $0.42 so far this month.")
    answer = types.GenerateContentResponse(
        candidates=[
            types.Candidate(content=types.Content(role="model", parts=[part]), finish_reason="STOP")
        ]
    )
    agent = BeerAgent()
    agent.client = genai.Client(api_key="synthetic")
    agent.client.aio.models.generate_content = AsyncMock(return_value=answer)
    reply = await beerdev.process(msg("beerdev what's our spend?"), agent)
    assert reply == "About $0.42 so far this month."


async def test_app_status_is_curated_and_json_safe(pg):
    await setup(pg)
    await delivery.accept_message(msg("a private message", id="f1"))
    await pg.execute("""UPDATE message_inbox SET state='failed', error_code='model_error',
        error_detail='RuntimeError at agent.py:1'""")
    _, tools = tools_for()
    status = await tools["app_status"]()
    text = json.dumps(status)  # Timestamps and all: safe for the model and the trace.
    assert status["recent_failures"][0]["error_code"] == "model_error"
    assert "a private message" not in text and {"spend", "version"} <= status.keys()


async def test_recent_messages_reads_this_groups_kept_chat(pg):
    # The owner asked beerdev to check the messages behind a count; it couldn't see any.
    await setup(pg)
    await delivery.accept_message(msg("+2 beers", id="a1"))
    await pg.execute(
        """UPDATE message_inbox SET state='completed', reply=$1,
           tool_results='[{"name": "log_drinks"}, {"name": "reply"}]' WHERE message_id='a1'""",
        "+2🍺 for Pal. " + "!" * 300,
    )
    post = msg("+2🍺 for Pal.", id="a2", user="b").model_copy(
        update={"sender_type": "bot", "name": "beerius"}
    )
    await delivery.accept_context(post, "beerius")
    await delivery.accept_message(msg("expired", id="a3"))
    await pg.execute("UPDATE message_inbox SET payload=NULL WHERE message_id='a3'")
    await delivery.accept_message(
        msg("another group", id="a4").model_copy(update={"group_id": "g2"})
    )
    await delivery.accept_message(msg("beerdev what happened?", id="m1"), "beerdev")  # This one.
    _, tools = tools_for(message_id="m1")
    found = (await tools["recent_messages"]())["messages"]
    assert [(m["from"], m["text"], m["tools"]) for m in found] == [
        ("Pal", "+2 beers", ["log_drinks", "reply"]),
        ("beerius (bot)", "+2🍺 for Pal.", []),
    ]
    assert found[0]["agent"] == "beerius" and found[0]["state"] == "completed"
    assert len(found[0]["reply"]) == 200 and found[1]["reply"] is None
    assert re.fullmatch(r"\w{3} \w{3} \d\d \d\d:\d\d [AP]M", found[0]["at"])  # Eastern.
    assert [m["text"] for m in (await tools["recent_messages"](limit=0))["messages"]] == [
        "+2🍺 for Pal."
    ]
    rows = [(f"n{i}", msg("hi", id=f"n{i}").model_dump_json()) for i in range(55)]
    await pg.executemany(
        "INSERT INTO message_inbox(group_id,message_id,payload) VALUES('g1',$1,$2::jsonb)", rows
    )
    assert len((await tools["recent_messages"](limit=500))["messages"]) == 50


async def test_drink_log_lists_a_days_entries_with_the_messages_that_logged_them(pg):
    await setup(pg)
    users = {}
    for uid, name in [("pal", "Pal Smith"), ("pj", "Pal Jones"), ("kim", "Kim"), ("zed", "Zed")]:
        users[uid] = await pg.fetchval(
            "INSERT INTO users(groupme_user_id,name) VALUES($1,$2) RETURNING id", uid, name
        )
    for text, id in [("+2 beers", "d1"), ("+2 beers", "d2"), ("+1 wine", "d3")]:
        await delivery.accept_message(msg(text, id=id))
    await pg.execute("UPDATE message_inbox SET payload=NULL WHERE message_id='d3'")  # Expired.
    today = datetime.now(EASTERN).date()
    noon, yesterday = datetime.combine(today, time(12), EASTERN), today - timedelta(days=1)
    entries = [
        ("pal", "g1", 2, "beer", "d1", noon),
        ("pal", "g1", 2, "beer", "d2", noon + timedelta(minutes=1)),  # Logged twice?
        ("pal", "g1", 1, "wine", "d3", noon + timedelta(minutes=2)),
        ("kim", "g1", 1, "cocktail", None, noon),
        ("pj", "g1", 5, "beer", None, datetime.combine(yesterday, time(23, 30), EASTERN)),
        ("zed", "g2", 9, "beer", None, noon),  # Another group's.
    ]
    await pg.executemany(
        """INSERT INTO beers(user_id, group_id, quantity, drink_type, message_id, logged_at)
           VALUES($1, $2, $3, $4, $5, $6)""",
        [(users[uid], *rest) for uid, *rest in entries],
    )
    ctx = beerdev.Context("g1", "q1", False, "", sender_id="pal")
    tools = {tool.__name__: tool for tool in beerdev.create_tools(ctx)}
    log = await tools["drink_log"](person="pal smith")
    assert (log["day"], log["total"], log["by_type"]) == (
        today.isoformat(),
        5,
        {"beer": 4, "wine": 1},
    )
    assert [(e["quantity"], e.get("message"), e.get("message_id")) for e in log["entries"]] == [
        (2, "Pal: +2 beers", None),
        (2, "Pal: +2 beers", None),
        (1, None, "d3"),  # Its text expired with the inbox's three days.
    ]
    assert log["entries"][0]["at"] == "12:00 PM" and log["entries"][0]["person"] == "Pal Smith"
    assert (await tools["drink_log"](person="me"))["total"] == 5
    assert (await tools["drink_log"](person="KIM"))["entries"][0]["message_id"] is None
    assert (await tools["drink_log"]())["total"] == 6  # Everyone today, this group only.
    assert (await tools["drink_log"](day=yesterday.isoformat()))["total"] == 5
    for person, error in [("pal", "Several members match"), ("zed", "No member is named")]:
        with pytest.raises(ValueError, match=error):
            await tools["drink_log"](person=person)
    with pytest.raises(ValueError, match="YYYY-MM-DD"):
        await tools["drink_log"](day="Dec 24")


async def test_file_request_never_names_a_member_because_issues_are_public(pg, monkeypatch):
    await setup(pg)
    calls = []
    github(monkeypatch, ISSUES, calls)
    monkeypatch.setattr(beerdev, "dispatch", lambda workflow, every: None)
    for uid, name, group in [
        ("a", "Aidan Murphy", "g1"),
        ("w", "Will", "g1"),
        ("j", "Jo", "g1"),
        ("d", "The Dude", "g1"),
        ("z", "Zed", "g2"),
    ]:
        user = await pg.fetchval(
            "INSERT INTO users(groupme_user_id,name) VALUES($1,$2) RETURNING id", uid, name
        )
        await pg.execute("INSERT INTO beers(user_id, group_id) VALUES($1, $2)", user, group)
    ctx = beerdev.Context("g1", "m7", False, "", sender_name="Kim Lee")
    tools = {tool.__name__: tool for tool in beerdev.create_tools(ctx)}
    for title, details in [
        ("Track records for Aidan", "Asked in chat."),
        ("Track records", "aidan murphy wants them."),
        ("Track records", "Kim asked."),  # The sender, who never logged a drink here.
        ("Track records", "Will asked for it."),  # A first name, capitalized as names are.
    ]:
        with pytest.raises(ValueError, match="rephrase without names"):
            await tools["file_request"]("feature", title, details)
    assert calls == []  # Nothing reached GitHub.
    # Whole words of 3+ letters, never filler, only this group's members, and a first name only
    # capitalized: "will" in ordinary text isn't Will.
    details = "Users will see their best day. Jo, Aidans, and Zed."
    result = await tools["file_request"]("feature", "Track the best day", details)
    assert result["status"] == "filed"


async def test_beerdev_answers_post_as_its_bot_in_the_thread(pg, monkeypatch):
    await setup(pg)
    agent = BeerAgent()
    beerius = AsyncMock(side_effect=AssertionError("Beerius must never see beerdev's messages"))
    monkeypatch.setattr(agent, "process_message", beerius)
    monkeypatch.setattr(beerdev, "process", AsyncMock(return_value="🤓 $0.42 so far."))
    monkeypatch.setattr(delivery.settings, "beerdev_bot_id", "beerdev-bot")
    await delivery.accept_message(msg("beerdev what's our spend?", id="q1"), "beerdev")
    assert await delivery.execute_one(agent)
    sender = SimpleNamespace(deliver_message=AsyncMock(return_value=DeliveryResult("sent")))
    assert await delivery.deliver_one(sender)
    assert sender.deliver_message.await_args.kwargs == {
        "group_id": "g1",
        "bot_id": "beerdev-bot",
        "reply_to": "q1",
    }
    # Beerius's history never claims beerdev's answer as its own: it shows the question only
    # until beerdev's own post comes back as beerdev's.
    monkeypatch.setattr(agent, "process_message", AsyncMock(return_value=None))
    await delivery.accept_message(msg("+1 beer", id="b1"))
    assert await delivery.execute_one(agent)
    history = agent.process_message.await_args.args[1]
    assert [(m.name, m.text) for m in history] == [("Pal", "beerdev what's our spend?")]


def gemini_tools(monkeypatch) -> tuple[BeerAgent, dict]:
    """beerdev's tools on a synthetic Gemini client, with the configured model pinned."""
    from google import genai

    agent = BeerAgent()
    agent.client = genai.Client(api_key="synthetic")
    monkeypatch.setattr(beerdev.settings, "llm_model", "gemini-3.6-flash")
    ctx = beerdev.Context("g1", "m1", False, "")
    return agent, {tool.__name__: tool for tool in beerdev.create_tools(ctx, agent)}


async def test_models_lists_the_keys_text_models_with_their_prices(monkeypatch):
    from google.genai import errors, types

    listed = [
        ("gemini-3.6-flash", "generateContent", "countTokens"),
        ("gemini-4-hydrogen", "generateContent"),
        ("gemini-9-flash", "generateContent"),  # Newer than the price table.
        ("gemini-3.6-flash-preview-tts", "generateContent"),
        ("gemini-3.6-flash-image", "generateContent"),
        ("gemini-live-3.6-flash", "bidiGenerateContent", "generateContent"),
        ("gemini-robotics-er-2", "generateContent"),
        ("gemini-embedding-002", "embedContent"),
        ("gemma-4-27b-it", "generateContent"),
    ]

    async def pages():
        for name, *actions in listed:
            yield types.Model(name=f"models/{name}", supported_actions=actions)

    agent, tools = gemini_tools(monkeypatch)
    agent.client.aio.models.list = AsyncMock(return_value=pages())
    prices = {
        "gemini-3.6-flash": [
            (date(2026, 1, 1), 0.75, 3.75, 0.075),
            (date(2027, 1, 1), 1.5, 7.5, 0.15),
        ],
        "gemini-4-hydrogen": [(date(2026, 1, 1), 1.5, 7.5, 0.075)],
    }
    monkeypatch.setattr(beerdev.usage, "PRICES", prices)
    found = await tools["models"]()
    flash = [["2026-01-01", 0.75, 3.75, 0.075], ["2027-01-01", 1.5, 7.5, 0.15]]  # It doubles.
    assert found["configured"] == {"gemini-3.6-flash": flash}
    assert found["available"] == {
        "gemini-3.6-flash": flash,
        "gemini-4-hydrogen": [["2026-01-01", 1.5, 7.5, 0.075]],
        "gemini-9-flash": None,
    }
    assert found["unpriced"] == ["gemini-9-flash"]
    agent.client.aio.models.list = AsyncMock(side_effect=errors.ServerError(503, {}))
    with pytest.raises(ValueError, match="didn't list"):
        await tools["models"]()
    _, tools = tools_for()  # No Gemini client (another provider): an error to report.
    with pytest.raises(ValueError, match="Gemini client"):
        await tools["models"]()


async def test_web_search_grounds_an_answer_counts_its_tokens_and_stops_for_the_day(monkeypatch):
    from google.genai import types

    redirect = "https://vertexaisearch.cloud.google.com/grounding-api-redirect/abc"
    grounding = types.GroundingMetadata(
        grounding_chunks=[
            types.GroundingChunk(web=types.GroundingChunkWeb(uri=redirect, title="ai.google.dev")),
            types.GroundingChunk(),  # Not a web source.
        ]
    )
    part = types.Part(text="gemini-3.8-flash costs $0.75 per 1M input tokens. " * 50)
    answer = types.GenerateContentResponse(
        candidates=[
            types.Candidate(
                content=types.Content(role="model", parts=[part]),
                finish_reason="STOP",
                grounding_metadata=grounding,
            )
        ],
        usage_metadata=types.GenerateContentResponseUsageMetadata(
            prompt_token_count=40, candidates_token_count=300
        ),
    )
    agent, tools = gemini_tools(monkeypatch)
    agent.client.aio.models.generate_content = AsyncMock(return_value=answer)
    recorded = []
    monkeypatch.setattr(beerdev.usage, "record", lambda *args: recorded.append(args))
    monkeypatch.setattr(beerdev, "SEARCHES", Counter())
    found = await tools["web_search"]("Gemini 3.8 Flash API price")
    assert len(found["answer"]) == 1200
    assert found["sources"] == [{"title": "ai.google.dev", "url": redirect}]
    call = agent.client.aio.models.generate_content.call_args.kwargs
    assert (call["model"], call["contents"]) == ("gemini-3.6-flash", "Gemini 3.8 Flash API price")
    assert call["config"].tools[0].google_search is not None  # Grounded in Google Search.
    assert recorded == [("beerdev", "gemini-3.6-flash", answer.usage_metadata)]
    for _ in range(beerdev.SEARCHES_A_DAY - 1):
        await tools["web_search"]("again")
    with pytest.raises(ValueError, match="No searches left today"):
        await tools["web_search"]("one too many")
    assert agent.client.aio.models.generate_content.await_count == beerdev.SEARCHES_A_DAY


def test_the_image_ships_every_doc_beerdev_can_read():
    # read_doc serves files from the image; a doc missing there is an error in chat.
    dockerfile = (beerdev.ROOT / "Dockerfile").read_text()
    copied = " ".join(re.findall(r"^COPY --chown=\S+ (.+?) \./", dockerfile, re.M)).split()
    for doc in beerdev.DOCS:
        assert doc in copied or f"{doc.split('/')[0]}/" in copied, doc


def answering(*turns):
    """A Beerius client whose model takes these turns: a list of (tool, args) calls, or text."""
    from google import genai
    from google.genai import types

    responses = []
    for n, turn in enumerate(turns):
        parts = (
            [types.Part(text=turn)]
            if isinstance(turn, str)
            else [
                types.Part(function_call=types.FunctionCall(name=name, args=args, id=f"c{n}-{i}"))
                for i, (name, args) in enumerate(turn)
            ]
        )
        content = types.Content(role="model", parts=parts)
        responses.append(
            types.GenerateContentResponse(
                candidates=[types.Candidate(content=content, finish_reason="STOP")]
            )
        )
    agent = BeerAgent()
    agent.client = genai.Client(api_key="synthetic")
    agent.client.aio.models.generate_content = AsyncMock(side_effect=responses)
    return agent


async def test_beerdev_sees_the_recent_chat(pg):
    # Sent its way by Beerius, a member asked beerdev about a chat it couldn't see.
    await setup(pg)
    asked = msg("beerius can you track single-day records?", id="h1")
    pointed = GroupMeMessage(
        id="h2",
        group_id="g1",
        user_id="b",
        sender_id="b",
        sender_type="bot",
        name="beerius",
        text='Ask beerdev: "beerdev, can you track single-day records?" ' + "!" * 300,
        created_at=0,
    )
    for earlier in (asked, pointed):
        await delivery.accept_context(earlier, "beerius")
    await delivery.accept_message(msg("beerdev do that", id="q1"), "beerdev")
    agent = answering([("reply", {"message": "On it."})])
    assert await delivery.execute_one(agent)
    system = agent.client.aio.models.generate_content.call_args.kwargs["config"].system_instruction
    assert system.split("Recent chat (oldest first):\n")[1].splitlines() == [
        "  [Pal]: beerius can you track single-day records?",
        f"  [beerius (bot)]: {pointed.text[:200]}",
    ]


def offered(agent) -> list[tuple[set[str], str]]:
    """Each model call's tool names and system prompt."""
    calls = agent.client.aio.models.generate_content.call_args_list
    return [
        (
            {d.name for d in call.kwargs["config"].tools[0].function_declarations},
            call.kwargs["config"].system_instruction,
        )
        for call in calls
    ]


async def handed(pg, monkeypatch, message, agent: str, *turns):
    """Run one message through execution and delivery. Returns the model agent, the usage
    sources it recorded, the stored inbox row, and how the reply was sent."""
    await setup(pg)
    sources = []
    monkeypatch.setattr(beerdev.usage, "record", lambda source, *_: sources.append(source))
    monkeypatch.setattr(delivery.settings, "beerdev_bot_id", "beerdev-bot")
    model = answering(*turns)
    await delivery.accept_message(message, agent)
    assert await delivery.execute_one(model)
    row = await pg.fetchrow("SELECT agent, state, reply, tool_results FROM message_inbox")
    sender = SimpleNamespace(deliver_message=AsyncMock(return_value=DeliveryResult("sent")))
    assert await delivery.deliver_one(sender)
    return model, sources, row, sender.deliver_message.await_args


async def test_beerius_hands_messages_for_beerdev_over_and_beerdev_answers_as_itself(
    pg, monkeypatch
):
    # "Should we add a tea counter", without "beerdev", got only 'Ask beerdev: "beerdev, …"'.
    model, sources, row, sent = await handed(
        pg,
        monkeypatch,
        msg("Should we add a tea counter", id="t1"),
        "beerius",
        [("hand_to_beerdev", {})],
        [("hand_to_beerius", {})],  # Not offered: a message is handed over once.
        [("reply", {"message": "🤓 A tea counter could log cups like drinks."})],
    )
    (beerius, _), (first, prompt), (again, _) = offered(model)
    assert "hand_to_beerdev" in beerius and "hand_to_beerius" not in first | again
    assert "Beerius handed you this message" in prompt
    # Stored with the reply, so it posts as beerdev, threaded, and replies to it reach beerdev.
    assert (row["agent"], row["state"]) == ("beerdev", "completed")
    assert row["reply"] == "🤓 A tea counter could log cups like drinks."
    assert [tool["name"] for tool in json.loads(row["tool_results"])] == [
        "hand_to_beerdev",
        "reply",
    ]
    assert sent.kwargs == {"group_id": "g1", "bot_id": "beerdev-bot", "reply_to": "t1"}
    assert sources == ["beerius", "beerdev", "beerdev"]


async def test_beerdev_hands_drink_questions_to_beerius(pg, monkeypatch):
    # "Beerdev what was my single day record?" got "I don't track drinks… use !mystats".
    model, sources, row, sent = await handed(
        pg,
        monkeypatch,
        msg("Beerdev what was my single day record?", id="r1"),
        "beerdev",
        [("hand_to_beerius", {})],
        [("get_daily_records", {})],
        [("reply", {"message": "Your record: 9🍺 in one day."})],
    )
    (beerdev_tools, _), (first, prompt), _ = offered(model)
    assert "hand_to_beerius" in beerdev_tools and "hand_to_beerdev" not in first
    assert "beerdev handed you this message" in prompt
    assert (row["agent"], row["reply"]) == ("beerius", "Your record: 9🍺 in one day.")
    assert sent.args == ("Your record: 9🍺 in one day.",) and sent.kwargs == {"group_id": "g1"}
    assert sources == ["beerdev", "beerius", "beerius"]


QUEUED = "💡 Queued: Track naps (https://github.com/alexeldeib/beerbot/issues/{}). I'll post when it ships."


async def test_a_filed_request_keeps_its_confirmation(pg, monkeypatch):
    await setup(pg)
    github(monkeypatch, ISSUES, [])
    monkeypatch.setattr(beerdev, "dispatch", lambda workflow, every: None)
    agent = answering(
        [("file_request", {"kind": "feature", "title": "Track naps", "details": "Log naps."})],
        [("reply", {"message": QUEUED.format(77)})],
    )
    assert await beerdev.process(msg("beerdev track naps", id="m9"), agent) == QUEUED.format(77)


async def test_a_claim_no_tool_backed_is_corrected(monkeypatch):
    # Out of steps, the model once confirmed a request it never filed, with a guessed link.
    github(monkeypatch, ISSUES, [])
    agent = answering([("reply", {"message": QUEUED.format(59)})])
    assert await beerdev.process(msg("beerdev track naps", id="m9"), agent) == beerdev.UNFILED
    agent = answering([("reply", {"message": "I have queued that for you."})])
    assert await beerdev.process(msg("beerdev track naps", id="m9"), agent) == beerdev.UNFILED
    # Answers that mention the queue, or cite what request_queue returned, stand.
    agent = answering(
        [("request_queue", {})],
        [("reply", {"message": "Already queued: https://github.com/alexeldeib/beerbot/issues/31"})],
    )
    reply = await beerdev.process(msg("beerdev is naps queued?", id="m9"), agent)
    assert reply.endswith("/issues/31")
    agent = answering([("reply", {"message": "Nothing is queued right now."})])
    assert await beerdev.process(msg("beerdev what's queued?", id="m9"), agent) == (
        "Nothing is queued right now."
    )


async def test_running_out_of_steps_never_confirms_an_unfiled_request(monkeypatch):
    # The incident: every round went to reading docs, and the forced last turn "confirmed" it.
    from src.beerbot import model_runtime

    github(monkeypatch, ISSUES, [])
    reads = [
        [("read_doc", {"path": "README.md"})] for _ in range(beerdev.settings.agent_max_tool_calls)
    ]
    agent = answering(*reads, [("reply", {"message": QUEUED.format(59)})])
    assert await beerdev.process(msg("beerdev stop the weekly post", id="m9"), agent) == (
        beerdev.UNFILED
    )
    last = agent.client.aio.models.generate_content.call_args.kwargs["contents"][-1]
    assert "nothing more will run" in last.parts[-1].text  # The last turn is told so.
    assert "didn't get to do" in model_runtime.FINAL_TURN_NOTE
