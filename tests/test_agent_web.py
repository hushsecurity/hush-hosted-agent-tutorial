import logging
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest
from uvicorn.logging import AccessFormatter

from agent import web
from agent.__main__ import basic_auth_from
from agent.gateway import ExpensesThroughGateway, Outcome
from agent.identity import Session
from tests.fake_hush import FakeHush
from tests.test_agent_identity import identity_for

pytestmark = pytest.mark.anyio

AGENT_URL = "http://localhost:8080"


def app_for(hush: FakeHush, tmp_path, agent_url: str = AGENT_URL):
    identity = identity_for(hush, tmp_path)
    return web.build(identity, ExpensesThroughGateway(identity, "custom-expenses"), agent_url)


async def sign_in_with(client: httpx2.AsyncClient) -> None:
    sign_in = await client.get("/signin")
    state = parse_qs(urlsplit(sign_in.headers["location"]).query)["state"][0]
    assert (await client.get("/callback", params={"state": state, "code": "code-1"})).status_code in (302, 307)


async def signed_in_client(hush: FakeHush, tmp_path) -> httpx2.AsyncClient:
    app = app_for(hush, tmp_path)
    client = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=AGENT_URL)
    await sign_in_with(client)
    return client


async def test_signed_in_user(tmp_path):
    client = await signed_in_client(FakeHush(), tmp_path)
    assert (await client.get("/api/me")).json()["email"] == "dana@example.com"


async def test_refused_when_not_assigned(tmp_path):
    client = await signed_in_client(FakeHush(user_email="sam@example.com"), tmp_path)
    assert (await client.post("/api/expenses/list")).json()["kind"] == "not_assigned"


async def test_the_sign_in_is_the_first_event(tmp_path):
    client = await signed_in_client(FakeHush(), tmp_path)
    [event] = (await client.get("/api/activity")).json()["events"]
    assert (event["kind"], event["email"]) == ("signin", "dana@example.com")


async def test_the_activity_is_this_users_oldest_first_and_lasts_as_long_as_the_sign_in(tmp_path, monkeypatch):
    async def run(self, session, tool, arguments):
        session.activity.events.append({"tool": tool})
        return Outcome("done", data=[])

    monkeypatch.setattr(ExpensesThroughGateway, "run", run)
    client = await signed_in_client(FakeHush(), tmp_path)
    await client.post("/api/expenses/list")
    await client.post("/api/expenses/delete", content='{"expense_id": 1}')
    assert [e.get("tool") for e in (await client.get("/api/activity")).json()["events"]] == [None, "list_expenses", "delete_expense"]

    other = httpx2.AsyncClient(transport=client._transport, base_url=AGENT_URL)
    assert (await other.get("/api/activity")).json() == {"events": []}

    await client.post("/api/signout")
    assert (await client.get("/api/activity")).json() == {"events": []}


async def test_a_sign_in_hush_refuses_keeps_no_session(tmp_path):
    app = app_for(FakeHush(registered=False), tmp_path)
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=AGENT_URL) as client:
        resp = await client.get("/signin")
    assert resp.status_code == 307
    assert parse_qs(urlsplit(resp.headers["location"]).query)["signin_error"][0].startswith(
        "Hush didn't accept the agent's identity")
    assert "set-cookie" not in resp.headers


async def test_a_refused_sign_in_is_reported(tmp_path):
    app = app_for(FakeHush(), tmp_path)
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=AGENT_URL) as client:
        resp = await client.get("/callback", params={"error": "access_denied", "error_description": "nope"})
    assert resp.status_code == 307
    assert resp.headers["location"] == "/?signin_error=nope"


async def test_another_browser_is_not_signed_in(tmp_path):
    client = await signed_in_client(FakeHush(), tmp_path)
    other = httpx2.AsyncClient(transport=client._transport, base_url=AGENT_URL)

    assert (await other.get("/api/me")).json() == {"signed_in": False}
    assert (await other.post("/api/expenses/list")).json()["kind"] == "signed_out"


async def test_no_session_until_a_sign_in_starts(tmp_path):
    app = app_for(FakeHush(), tmp_path)
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=AGENT_URL) as client:
        for path in ("/", "/healthz", "/api/me"):
            assert "set-cookie" not in (await client.get(path)).headers, path
        assert "set-cookie" in (await client.get("/signin")).headers


async def test_the_cookie_is_secure_when_the_agent_is_on_https(tmp_path):
    app = app_for(FakeHush(), tmp_path, "https://agent.example.com")
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url="https://agent.example.com") as client:
        assert "secure" in (await client.get("/signin")).headers["set-cookie"].lower()


async def test_a_page_with_a_password_asks_for_it(tmp_path):
    identity = identity_for(FakeHush(), tmp_path)
    app = web.build(identity, ExpensesThroughGateway(identity, "custom-expenses"), AGENT_URL,
                    basic_auth=("hush", "s3cret"))
    async with httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app), base_url=AGENT_URL) as client:
        for path in ("/", "/api/me", "/signin", "/callback"):
            resp = await client.get(path)
            assert resp.status_code == 401, path
            assert resp.headers["www-authenticate"].startswith("Basic ")
            assert "set-cookie" not in resp.headers
        assert (await client.post("/api/start-over", auth=("hush", "s3cret!"))).status_code == 401
        assert (await client.get("/api/me", headers={"Authorization": "Basic !!"})).status_code == 401
        assert (await client.get("/healthz")).status_code == 200

        client.auth = ("hush", "s3cret")
        assert (await client.get("/api/me")).json() == {"signed_in": False}
        await sign_in_with(client)
        assert (await client.get("/api/me")).json()["signed_in"] is True


@pytest.mark.parametrize("environ, expected", [
    ({}, None),
    ({"BASIC_AUTH_USERNAME": "hush", "BASIC_AUTH_PASSWORD": "s3 cret"}, ("hush", "s3 cret")),
])
def test_the_page_password_is_read(environ, expected):
    assert basic_auth_from(environ) == expected


@pytest.mark.parametrize("environ", [
    {"BASIC_AUTH_USERNAME": "hush"},
    {"BASIC_AUTH_PASSWORD": "s3cret"},
    {"BASIC_AUTH_USERNAME": "hush", "BASIC_AUTH_PASSWORD": ""},
    {"BASIC_AUTH_USERNAME": "hush", "BASIC_AUTH_PASSWORD": "s3cret\n"},
    {"BASIC_AUTH_USERNAME": " hush", "BASIC_AUTH_PASSWORD": "s3cret"},
])
def test_a_page_password_no_one_could_type_is_refused(environ):
    with pytest.raises(ValueError):
        basic_auth_from(environ)


async def test_an_exchange_that_fails_is_reported(tmp_path):
    client = await signed_in_client(FakeHush(), tmp_path)
    (tmp_path / "token").unlink()

    assert (await client.post("/api/expenses/list")).json()["kind"] == "error"
    [_, event] = (await client.get("/api/activity")).json()["events"]
    assert "token" in event["exchange"]["error"]


async def test_a_consent_check_that_fails_is_reported(tmp_path):
    client = await signed_in_client(FakeHush(), tmp_path)
    (tmp_path / "token").unlink()

    resp = await client.get("/api/consent/req-1")
    assert resp.status_code == 502


@pytest.mark.parametrize("body", ['{"amount": "lots"}', '{"amount": "inf"}', '{"amount": -3}', "[]", "not json"])
async def test_bad_submit_input_is_a_400(tmp_path, body):
    client = await signed_in_client(FakeHush(), tmp_path)
    resp = await client.post("/api/expenses/submit", content=body)
    assert resp.status_code == 400


@pytest.mark.parametrize("expense_id", ["1001.9", '"abc"', '"²"', "true", "null"])
async def test_a_delete_needs_a_whole_number_id(tmp_path, expense_id):
    client = await signed_in_client(FakeHush(), tmp_path)
    resp = await client.post("/api/expenses/delete", content=f'{{"expense_id": {expense_id}}}')
    assert resp.status_code == 400


async def test_a_whole_number_id_is_accepted(tmp_path, monkeypatch):
    sent = []

    async def run(self, session, tool, arguments):
        sent.append(arguments)
        return Outcome("done")

    monkeypatch.setattr(ExpensesThroughGateway, "run", run)
    client = await signed_in_client(FakeHush(), tmp_path)
    for expense_id in ("1001", '"1002"'):
        assert (await client.post("/api/expenses/delete", content=f'{{"expense_id": {expense_id}}}')).status_code == 200
    assert sent == [{"expense_id": 1001}, {"expense_id": 1002}]


async def test_a_session_the_agent_no_longer_has_is_told_to_sign_in_again(tmp_path):
    client = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app_for(FakeHush(), tmp_path)),
                                base_url=AGENT_URL, cookies={web.SESSION_COOKIE: "from-before-a-restart"})
    assert "sign in again" in (await client.post("/api/expenses/list")).json()["message"]

    # Signed in again, the session is like any other: losing the sign-in later
    # isn't a restart.
    sign_in = await client.get("/signin")
    state = parse_qs(urlsplit(sign_in.headers["location"]).query)["state"][0]
    await client.get("/callback", params={"state": state, "code": "code-1"})
    assert (await client.get("/api/me")).json()["signed_in"]
    await client.post("/api/signout")
    assert (await client.post("/api/expenses/list")).json()["message"] == "sign in first"

    fresh = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app_for(FakeHush(), tmp_path)), base_url=AGENT_URL)
    assert (await fresh.post("/api/expenses/list")).json()["message"] == "sign in first"


NO_OUTCOME = {"message": "", "data": None, "url": None, "request_id": None}


async def test_a_session_the_agent_no_longer_has_reads_as_signed_out(tmp_path):
    client = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app_for(FakeHush(), tmp_path)),
                                base_url=AGENT_URL, cookies={web.SESSION_COOKIE: "from-before-a-restart"})
    listed = (await client.post("/api/expenses/list")).json()
    assert listed["kind"] == "signed_out"
    assert "sign in again" in listed["message"]


@pytest.mark.parametrize("data, expected", [
    ([{"id": 1}], [{"id": 1}]),
    ({"id": 1}, [{"id": 1}]),
    ([], []),
])
async def test_expenses_listed_are_a_list(tmp_path, monkeypatch, data, expected):
    async def run(self, session, tool, arguments):
        return Outcome("done", data=data)

    monkeypatch.setattr(ExpensesThroughGateway, "run", run)
    client = await signed_in_client(FakeHush(), tmp_path)
    assert (await client.post("/api/expenses/list")).json() == {**NO_OUTCOME, "kind": "done", "data": expected}


async def test_a_list_answer_that_isnt_a_list_is_an_error(tmp_path, monkeypatch):
    async def run(self, session, tool, arguments):
        return Outcome("done", data="Expenses is down for maintenance")

    monkeypatch.setattr(ExpensesThroughGateway, "run", run)
    client = await signed_in_client(FakeHush(), tmp_path)
    listed = (await client.post("/api/expenses/list")).json()
    assert listed["kind"] == "error"
    assert "Expenses is down for maintenance" in listed["message"]


def test_the_access_log_leaves_out_the_sign_in_code():
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1:5000", "GET", "/callback?code=code-1&state=s", "1.1", 307), None)
    assert web.WithoutQueries().filter(record)
    line = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s', use_colors=False).format(record)
    assert line == '127.0.0.1:5000 - "GET /callback HTTP/1.1" 307 Temporary Redirect'


def shared_page(hush: FakeHush, tmp_path, presence: bool = True) -> httpx2.ASGITransport:
    identity = identity_for(hush, tmp_path)
    return httpx2.ASGITransport(app=web.build(identity, ExpensesThroughGateway(identity, "custom-expenses"), AGENT_URL,
                                              presence=presence))


def browser(transport: httpx2.ASGITransport) -> httpx2.AsyncClient:
    return httpx2.AsyncClient(transport=transport, base_url=AGENT_URL)


async def others_seen_by(client: httpx2.AsyncClient) -> list[dict]:
    return (await client.get("/api/presence")).json()["others"]


async def test_presence_is_off_unless_asked_for(tmp_path):
    page = shared_page(FakeHush(), tmp_path, presence=False)
    reader, other = browser(page), browser(page)
    resp = await reader.post("/api/active", json={})
    assert resp.json() == {"enabled": False}
    assert "set-cookie" not in resp.headers
    await sign_in_with(reader)
    assert (await other.get("/api/presence")).json() == {"enabled": False}


async def test_a_browser_the_reader_acts_in_is_seen_by_the_others_only(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "now", lambda: 1000.0)
    page = shared_page(FakeHush(), tmp_path)
    reader, other = browser(page), browser(page)
    assert await others_seen_by(other) == []

    resp = await reader.post("/api/active", json={})
    assert resp.json() == {"enabled": True}
    assert "set-cookie" in resp.headers
    monkeypatch.setattr(web, "now", lambda: 1090.0)
    assert await others_seen_by(other) == [{"ago": 90, "name": None}]
    assert await others_seen_by(reader) == []


async def test_only_what_the_reader_does_counts_not_the_page_polling(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(web, "now", lambda: clock[0])
    page = shared_page(FakeHush(), tmp_path)
    reader, other = browser(page), browser(page)
    await sign_in_with(reader)
    clock[0] = 1600.0
    for path in ("/", "/api/me", "/api/activity", "/api/presence"):
        await reader.get(path)
    assert await others_seen_by(other) == [{"ago": 600, "name": None}]

    await reader.post("/api/active", json={})
    assert await others_seen_by(other) == [{"ago": 0, "name": None}]


async def test_others_are_named_by_their_first_name_most_recent_first(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(web, "now", lambda: clock[0])
    page = shared_page(FakeHush(user_claims={"name": "Dana Levi"}), tmp_path)
    dana, quiet, other = browser(page), browser(page), browser(page)
    await sign_in_with(dana)
    clock[0] = 1100.0
    await quiet.post("/api/active", json={})
    clock[0] = 1200.0
    await dana.get("/api/presence")
    seen = (await other.get("/api/presence")).text
    assert "@" not in seen
    assert await others_seen_by(other) == [{"ago": 100, "name": None}, {"ago": 200, "name": "Dana"}]


@pytest.mark.parametrize("claims, expected", [
    ({"given_name": "Dana", "name": "Dana Levi"}, "Dana"),
    ({"name": " Dana  Levi "}, "Dana"),
    ({"given_name": " ", "name": "Dana"}, "Dana"),
    ({"email": "dana@example.com"}, None),
    ({"name": 7}, None),
])
def test_a_first_name_never_an_email(claims, expected):
    assert web.first_name(claims) == expected


async def test_a_browser_quiet_for_an_hour_is_no_longer_seen(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(web, "now", lambda: clock[0])
    page = shared_page(FakeHush(), tmp_path)
    reader, signed_in, other = browser(page), browser(page), browser(page)
    await reader.post("/api/active", json={})
    await sign_in_with(signed_in)
    # Their pages stay open, checking in.
    clock[0] = 1000.0 + web.PRESENCE_KEPT
    await reader.get("/api/presence")
    await signed_in.get("/api/presence")
    assert len(await others_seen_by(other)) == 2
    clock[0] += 1
    await signed_in.get("/api/presence")
    assert await others_seen_by(other) == []
    # Signed in, the browser keeps its session, and is seen again once it acts.
    assert (await signed_in.get("/api/me")).json()["signed_in"]
    await signed_in.post("/api/active", json={})
    assert len(await others_seen_by(other)) == 1


async def test_only_the_page_says_the_reader_acted(tmp_path):
    page = shared_page(FakeHush(), tmp_path)
    reader, other = browser(page), browser(page)
    resp = await reader.post("/api/active", content="{}", headers={"content-type": "text/plain"})
    assert resp.status_code == 403
    resp = await reader.post("/api/active", json={}, headers={"origin": "https://elsewhere.example.com"})
    assert resp.status_code == 403
    assert await others_seen_by(other) == []


async def test_acting_after_a_restart_still_tells_to_sign_in_again(tmp_path):
    page = shared_page(FakeHush(), tmp_path)
    reader = httpx2.AsyncClient(transport=page, base_url=AGENT_URL, cookies={web.SESSION_COOKIE: "from-before-a-restart"})
    await reader.post("/api/active", json={})
    assert "sign in again" in (await reader.post("/api/expenses/list")).json()["message"]
    await sign_in_with(reader)
    await reader.post("/api/signout")
    assert (await reader.post("/api/expenses/list")).json()["message"] == "sign in first"


async def test_starting_over_forgets_who_was_there(tmp_path):
    page = shared_page(FakeHush(), tmp_path)
    reader, other = browser(page), browser(page)
    await sign_in_with(reader)
    await other.post("/api/active", json={})
    assert (await other.post("/api/start-over", json={})).status_code == 200
    assert await others_seen_by(other) == []
    assert await others_seen_by(reader) == []


async def test_a_browser_whose_page_closed_is_no_longer_seen(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "now", lambda: 1000.0)
    page = shared_page(FakeHush(), tmp_path)
    reader, other = browser(page), browser(page)
    await reader.post("/api/active", json={})
    assert len(await others_seen_by(other)) == 1
    assert (await reader.post("/api/gone", json={})).json() == {"ok": True}
    assert await others_seen_by(other) == []
    # Open again, the page checks in, and the browser is seen as it was.
    await reader.get("/api/presence")
    assert await others_seen_by(other) == [{"ago": 0, "name": None}]


async def test_a_page_that_stops_checking_in_is_taken_for_closed(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(web, "now", lambda: clock[0])
    page = shared_page(FakeHush(), tmp_path)
    reader, other = browser(page), browser(page)
    await reader.post("/api/active", json={})
    clock[0] += web.PRESENCE_OPEN
    assert len(await others_seen_by(other)) == 1
    clock[0] += 1
    assert await others_seen_by(other) == []


async def test_checking_in_keeps_a_quiet_page_seen_but_is_not_acting(tmp_path, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(web, "now", lambda: clock[0])
    page = shared_page(FakeHush(), tmp_path)
    reader, other = browser(page), browser(page)
    await reader.post("/api/active", json={})
    for _ in range(5):
        clock[0] += 120
        await reader.get("/api/presence")
    assert await others_seen_by(other) == [{"ago": 600, "name": None}]


async def test_checking_in_alone_makes_no_session(tmp_path):
    page = shared_page(FakeHush(), tmp_path)
    reader, other = browser(page), browser(page)
    resp = await reader.get("/api/presence")
    assert "set-cookie" not in resp.headers
    assert "set-cookie" not in (await reader.post("/api/gone", json={})).headers
    assert await others_seen_by(other) == []


async def test_only_the_page_says_it_closed(tmp_path):
    page = shared_page(FakeHush(), tmp_path)
    reader, other = browser(page), browser(page)
    await reader.post("/api/active", json={})
    resp = await reader.post("/api/gone", content="{}", headers={"content-type": "text/plain"})
    assert resp.status_code == 403
    assert len(await others_seen_by(other)) == 1


def page_id(name: str) -> dict:
    return {web.PAGE_HEADER: name}


async def test_closing_one_of_a_browsers_pages_leaves_it_seen(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "now", lambda: 1000.0)
    page = shared_page(FakeHush(), tmp_path)
    reader, other = browser(page), browser(page)
    await reader.post("/api/active", json={}, headers=page_id("tab-1"))
    await reader.get("/api/presence", headers=page_id("tab-2"))
    await reader.post("/api/gone", json={}, headers=page_id("tab-1"))
    assert len(await others_seen_by(other)) == 1
    await reader.post("/api/gone", json={}, headers=page_id("tab-2"))
    assert await others_seen_by(other) == []


async def test_a_reloaded_page_stays_seen_whichever_arrives_first(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "now", lambda: 1000.0)
    page = shared_page(FakeHush(), tmp_path)
    reader, other = browser(page), browser(page)
    await reader.post("/api/active", json={}, headers=page_id("before"))
    # The new page checks in before the old one's goodbye arrives.
    await reader.get("/api/presence", headers=page_id("after"))
    await reader.post("/api/gone", json={}, headers=page_id("before"))
    assert len(await others_seen_by(other)) == 1


def test_pages_that_stopped_checking_in_are_dropped():
    session = Session()
    for at, tab in ((1000.0, "tab-1"), (1001.0, "tab-2"), (1100.0, "tab-3")):
        web.checked_in(session, tab, at)
    web.checked_in(session, "tab-3", 1001.0 + web.PRESENCE_OPEN + 1)
    assert list(session.pages) == ["tab-3"]
