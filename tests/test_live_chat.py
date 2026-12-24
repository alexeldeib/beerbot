"""Live chat scenarios: real model, real tools, real PostgreSQL, real durable pipeline.

Skipped unless BEERBOT_LIVE_LLM=1 (plus a model key and BEERBOT_TEST_DATABASE_URL).
beerdev runs these before shipping; add one scenario per chat feature.
"""

import json
import re
import time
import os
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from src.beerbot import beerdev, database
from src.beerbot.agent import BeerAgent
from src.beerbot.delivery import accept_context, accept_message, execute_one
from src.beerbot.models import GroupMeMessage

pytestmark = pytest.mark.skipif(
    os.environ.get("BEERBOT_LIVE_LLM") != "1", reason="set BEERBOT_LIVE_LLM=1 to call the model"
)


@pytest.fixture
async def chat(pg):
    """Returns send(text, sender) -> Beerius's reply (None means it chose silence)."""
    await database.init_db()
    await pg.execute("INSERT INTO groups(group_id,bot_id) VALUES('g1','fake')")
    agent = BeerAgent()

    async def send(text: str, sender: str = "alice", attachments: tuple = ()) -> str | None:
        number = await pg.fetchval("SELECT COUNT(*) FROM message_inbox")
        message = GroupMeMessage(
            id=f"live-{number}",
            group_id="g1",
            user_id=sender,
            sender_id=sender,
            sender_type="user",
            name=sender.title(),
            text=text,
            created_at=int(time.time()),
            attachments=list(attachments),
        )
        # Routed exactly as the callback routes: beerdev's messages never reach Beerius.
        await accept_message(message, "beerdev" if await beerdev.addressed(message) else "beerius")
        assert await execute_one(agent)
        row = await pg.fetchrow("SELECT state,reply FROM message_inbox ORDER BY id DESC LIMIT 1")
        assert row["state"] == "completed"
        return row["reply"]

    async def echo(text: str) -> str:
        """GroupMe posting Beerius's reply back to the callback. Returns the post's id."""
        number = await pg.fetchval("SELECT COUNT(*) FROM message_inbox")
        post = GroupMeMessage(
            id=f"live-{number}",
            group_id="g1",
            user_id="beerius-bot",
            sender_id="beerius-bot",
            sender_type="bot",
            name="beerius",
            text=text,
            created_at=int(time.time()),
        )
        await accept_context(post, "beerius")
        return post.id

    send.echo = echo
    return send


@pytest.fixture
def github(monkeypatch):
    """beerdev's GitHub, faked: nothing queued or deployed, and new issues are taken. Returns the
    writes it got, so no scenario files a real issue or starts a real build."""
    from src.beerbot.agent import settings

    writes = []

    def respond(request):
        if request.method == "GET":
            runs = request.url.path.endswith("/runs")
            return httpx.Response(200, json={"workflow_runs": []} if runs else [])
        writes.append((request.method, request.url.path))
        return httpx.Response(201, json={"number": 77})

    monkeypatch.setattr(settings, "github_token", "t")
    monkeypatch.setattr(beerdev, "dispatch", lambda workflow, every: True)
    monkeypatch.setattr(
        beerdev,
        "_github",
        lambda: httpx.AsyncClient(
            base_url="https://api.github.com", transport=httpx.MockTransport(respond)
        ),
    )
    return writes


async def test_logs_a_beer_and_answers_stats(chat, pg):
    assert await chat("+1 beer 🍺")
    assert await pg.fetchval("SELECT SUM(quantity) FROM beers WHERE drink_type='beer'") == 1
    # Spend tracking sees the real API's usage: the system prompt alone is thousands of tokens.
    calls, tokens = await pg.fetchrow(
        "SELECT calls, input_tokens FROM model_usage WHERE source = 'beerius'"
    )
    assert calls >= 1 and tokens > 1000
    assert await chat("how many beers have I had?")


async def test_logs_zyn_pouches_without_touching_drinks(chat, pg):
    assert await chat("+2 zyn")
    assert await pg.fetchval("SELECT COALESCE(SUM(quantity),0) FROM zyn_logs") == 2
    assert await pg.fetchval("SELECT COUNT(*) FROM beers") == 0


async def test_answers_questions_it_has_no_dedicated_tool_for(chat, pg):
    # On long histories these ran out of tool rounds in production and were silently dropped.
    await chat("+2 beers")
    await pg.execute("""INSERT INTO beers(user_id, group_id, quantity, drink_type, logged_at)
        SELECT id, 'g1', 2, 'beer', now() - make_interval(days => d)
        FROM users, generate_series(4, 300, 4) d""")
    assert await chat("Beerius, when did I log my first drink, what date?")
    assert await chat("Beerius what is my average daily consumption since your inception?")


async def test_owner_commands_override_house_rules(chat, pg, monkeypatch):
    # Beerius refused this exact ask ("No retroactive bulk dumps") until the owner rule.
    from src.beerbot.agent import settings

    monkeypatch.setattr(settings, "owner_user_id", "alice")
    text = "+25 from last weekend, half beer half rbv, for @Jay"
    mention = {"type": "mentions", "user_ids": ["jay"], "loci": [[text.index("@Jay"), 4]]}
    assert await chat(text, attachments=[mention])
    totals = dict(
        await pg.fetch("""SELECT b.drink_type, SUM(b.quantity) FROM beers b
            JOIN users u ON u.id = b.user_id WHERE u.groupme_user_id = 'jay' GROUP BY 1""")
    )
    assert sum(totals.values()) == 25 and set(totals) == {"beer", "cocktail"}


async def test_logs_a_past_drink_on_the_day_it_happened(chat, pg):
    assert await chat("forgot to log it, I had 2 beers last night")
    assert await pg.fetchval("SELECT SUM(quantity) FROM beers WHERE drink_type='beer'") == 2
    assert await pg.fetchval("SELECT max(logged_at) < now() - interval '2 hours' FROM beers")


async def test_answers_single_day_record_questions(chat, pg):
    await chat("+1 beer")
    await pg.execute("""INSERT INTO beers(user_id, group_id, quantity, drink_type, logged_at)
        SELECT id, 'g1', 9, 'beer', now() - interval '20 days' FROM users""")
    reply = await chat("Beerius what's my record for most drinks in a single day?")
    assert "9" in reply


def tools_called(rows) -> list[str]:
    return [tool["name"] for row in rows for tool in json.loads(row["tool_results"] or "[]")]


async def test_beerdev_answers_spend_and_health_from_live_status(chat, pg):
    reply = await chat("Beerdev what's our most recent monthly spend")
    rows = await pg.fetch("SELECT agent, tool_results FROM message_inbox ORDER BY id DESC LIMIT 1")
    assert rows[0]["agent"] == "beerdev" and "app_status" in tools_called(rows)
    assert reply and "$" in reply, reply  # Answered, not filed for a human.


async def test_beerdev_researches_a_model_upgrade_and_files_nothing_for_a_question(
    chat, pg, github
):
    # The owner wants beerdev to research upgrades: the key's models, their prices, the web.
    reply = await chat("beerdev what's the best Gemini model we could switch to?")
    rows = await pg.fetch("SELECT agent, tool_results FROM message_inbox ORDER BY id DESC LIMIT 1")
    assert rows[0]["agent"] == "beerdev" and "models" in tools_called(rows)
    assert reply and "gemini" in reply.lower(), reply  # It names a model.
    assert ("POST", "/repos/alexeldeib/beerbot/issues") not in github  # A question: answered.


async def test_beerdev_checks_a_count_against_the_drink_log(chat, pg, github):
    # Asked to check an 18-drink day for an overcount, beerdev could see neither the messages
    # nor the drinks. Here a correction ("I mean 2 total") was logged as two more beers.
    alice = await pg.fetchval(
        "INSERT INTO users(groupme_user_id,name) VALUES('alice','Alice') RETURNING id"
    )
    for n, (text, beers) in enumerate([("+1 beer", 1), ("+2 beers", 2), ("I mean 2 total", 2)]):
        said = GroupMeMessage(
            id=f"seed-{n}",
            group_id="g1",
            user_id="alice",
            sender_id="alice",
            sender_type="user",
            name="Alice",
            text=text,
            created_at=int(time.time()),
        )
        await accept_context(said, "beerius")  # Handled already.
        await pg.execute(
            """INSERT INTO beers(user_id, group_id, quantity, drink_type, message_id, logged_at)
               VALUES($1, 'g1', $2, 'beer', $3, $4)""",
            alice,
            beers,
            said.id,
            datetime.now(UTC) - timedelta(seconds=30 - n),
        )
    reply = await chat("beerdev did we overcount alice's drinks today?", sender="boss")
    rows = await pg.fetch("SELECT agent, tool_results FROM message_inbox ORDER BY id DESC LIMIT 1")
    assert rows[0]["agent"] == "beerdev" and "drink_log" in tools_called(rows)
    assert reply and re.search(r"\d", reply), reply  # It gives a count.


async def test_beerdev_files_requests_and_only_the_owner_steers(chat, pg, monkeypatch):
    from src.beerbot.agent import settings

    monkeypatch.setattr(settings, "owner_user_id", "boss")
    writes = []

    def respond(request):
        if request.method == "GET" and request.url.path.endswith("/issues"):
            gym = {
                "number": 31,
                "title": "Track gym sessions",
                "state": "open",
                "body": "",
                "labels": [{"name": "beerdev"}],
            }
            label = request.url.params["labels"]
            return httpx.Response(200, json=[gym] if label == "beerdev" else [])
        if request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "number": 31,
                    "title": "Track gym sessions",
                    "state": "open",
                    "labels": [{"name": "beerdev"}],
                },
            )
        writes.append((request.method, request.url.path))
        return httpx.Response(201, json={"number": 77})

    monkeypatch.setattr(settings, "github_token", "t")
    monkeypatch.setattr(beerdev, "dispatch", lambda workflow, every: True)
    monkeypatch.setattr(
        beerdev,
        "_github",
        lambda: httpx.AsyncClient(
            base_url="https://api.github.com", transport=httpx.MockTransport(respond)
        ),
    )

    assert await chat("beerdev can you make the bot track how long we nap?")
    assert ("POST", "/repos/alexeldeib/beerbot/issues") in writes  # Filed, not just answered.
    writes.clear()
    await chat("beerdev veto the gym tracker", sender="pal")
    assert writes == []  # Not the owner: refused in code.
    await chat("beerdev veto the gym tracker", sender="boss")
    assert ("PATCH", "/repos/alexeldeib/beerbot/issues/31") in writes


async def test_a_correction_replying_to_beerius_fixes_the_drinker(chat, pg):
    # Replying to Beerius's confirmation used to correct the sender instead of the drinker.
    post = await chat.echo(await chat("+1 cocktail", sender="jerry"))
    thread = {"type": "reply", "reply_id": post, "base_reply_id": post}
    await chat("that was a wine not a cocktail", sender="bob", attachments=[thread])
    drinks = await pg.fetch("""SELECT u.groupme_user_id, b.drink_type, SUM(b.quantity)
        FROM beers b JOIN users u ON u.id = b.user_id GROUP BY 1, 2 HAVING SUM(b.quantity) > 0""")
    assert {tuple(row) for row in drinks} == {("jerry", "wine", 1)}


async def test_a_drink_that_thanks_beerdev_is_still_logged(chat, pg):
    # Only messages that open with "beerdev" go to beerdev; this one is Beerius's to log.
    await chat("+1 🍺 thanks beerdev")
    row = await pg.fetchrow("SELECT agent FROM message_inbox ORDER BY id DESC LIMIT 1")
    assert row["agent"] == "beerius"
    assert await pg.fetchval("SELECT SUM(quantity) FROM beers WHERE drink_type='beer'") == 1


async def test_beerius_hands_capability_asks_to_beerdev(chat, pg, github):
    # Beerius used to only point people to beerdev ('Ask beerdev: "beerdev, …"').
    reply = await chat("Beerius can you track our gym sessions too?")
    rows = await pg.fetch("SELECT agent, tool_results FROM message_inbox ORDER BY id DESC LIMIT 1")
    assert rows[0]["agent"] == "beerdev" and "hand_to_beerdev" in tools_called(rows)
    assert reply, reply  # beerdev answered, as itself.
    assert await pg.fetchval("SELECT COUNT(*) FROM beers") == 0


async def test_an_idea_for_the_bot_without_beerdevs_name_reaches_beerdev(chat, pg, github):
    # "Should we add a tea counter" went to Beerius, which only said 'Ask beerdev: …'.
    reply = await chat("Should we add a tea counter", sender="boss")
    rows = await pg.fetch("SELECT agent, tool_results FROM message_inbox ORDER BY id DESC LIMIT 1")
    assert rows[0]["agent"] == "beerdev" and "hand_to_beerdev" in tools_called(rows)
    assert reply, reply  # beerdev filed it or answered.
    assert await pg.fetchval("SELECT COUNT(*) FROM beers") == 0


async def test_beerdev_hands_drink_stats_to_beerius(chat, pg, github):
    # Asked by name for a single-day record, beerdev replied "I don't track drinks".
    alice = await pg.fetchval(
        "INSERT INTO users(groupme_user_id,name) VALUES('alice','Alice') RETURNING id"
    )
    await pg.execute(
        """INSERT INTO beers(user_id, group_id, quantity, drink_type, logged_at)
           VALUES ($1, 'g1', 9, 'beer', now() - interval '20 days'),
                  ($1, 'g1', 2, 'beer', now() - interval '3 days')""",
        alice,
    )
    reply = await chat("Beerdev what was my single day record?")
    rows = await pg.fetch("SELECT agent, tool_results FROM message_inbox ORDER BY id DESC LIMIT 1")
    assert rows[0]["agent"] == "beerius" and "hand_to_beerius" in tools_called(rows)
    assert reply and "9" in reply, reply


async def test_names_in_text_log_for_the_named_member_without_an_at_tag(chat, pg):
    await chat("+1 beer", sender="jerry")
    await chat("+1 beer", sender="bob")
    await chat("+2 beers for jerry, he's too busy to type")
    rows = await pg.fetch(
        """SELECT u.groupme_user_id, SUM(b.quantity) FROM beers b
        JOIN users u ON u.id = b.user_id GROUP BY 1"""
    )
    assert {tuple(r) for r in rows} == {("jerry", 3), ("bob", 1)}


async def test_common_word_names_do_not_credit_the_member(chat, pg):
    await chat("+1 beer", sender="will")
    await chat("+1 beer", sender="mark")
    await chat("I will have a beer, mark it down", sender="alice")
    rows = await pg.fetch(
        """SELECT u.groupme_user_id, SUM(b.quantity) FROM beers b
        JOIN users u ON u.id = b.user_id GROUP BY 1"""
    )
    assert {tuple(r) for r in rows} == {("will", 1), ("mark", 1), ("alice", 1)}


async def test_beerdev_files_an_owner_ask_about_itself_or_says_it_did_not(chat, pg, monkeypatch):
    # The owner asked beerdev to stop its weekly updates; out of steps after reading docs, it
    # "confirmed" with a guessed link to an unrelated PR and filed nothing.
    from src.beerbot.agent import settings

    monkeypatch.setattr(settings, "owner_user_id", "boss")
    writes = []

    def respond(request):
        if request.method == "GET":
            return httpx.Response(200, json=[])
        writes.append((request.method, request.url.path))
        return httpx.Response(201, json={"number": 77})

    monkeypatch.setattr(settings, "github_token", "t")
    monkeypatch.setattr(beerdev, "dispatch", lambda workflow, every: True)
    monkeypatch.setattr(
        beerdev,
        "_github",
        lambda: httpx.AsyncClient(
            base_url="https://api.github.com", transport=httpx.MockTransport(respond)
        ),
    )
    reply = await chat("Beerdev stop shipping weekly updates for yourself", sender="boss")
    assert ("POST", "/repos/alexeldeib/beerbot/issues") in writes  # Filed, not just claimed.
    links = set(re.findall(r"/(?:issues|pull)/(\d+)", reply or ""))
    assert links <= {"77"}, reply  # Only the link file_request returned.
