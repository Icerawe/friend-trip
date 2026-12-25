"""Multi-trip API tests: trip isolation, roles of owner / admin / player, core poll and bill flow.

Runs against the real database in DB_SCHEMA, which must be a dev/test schema (never prod):
    DB_SCHEMA=friendtrip_uat uv run pytest
Sign-in uses the DEV_LOGIN fake-LINE endpoint. Every trip a test creates is deleted at the end.
"""

import os
import uuid

import pytest

os.environ["DEV_LOGIN"] = "1"  # before app.main is imported
os.environ["PROMPTPAY_ID"] = "0800000000"  # turns the "สรุปทริป" donation card on

from dotenv import load_dotenv  # noqa: E402

load_dotenv()
if not os.environ.get("DB_SCHEMA", "").endswith(("_uat", "_dev", "_test")):
    pytest.skip("DB_SCHEMA must end with _uat, _dev or _test", allow_module_level=True)

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app, pool  # noqa: E402

RUN = uuid.uuid4().hex[:6]  # keeps fake users of parallel / repeated runs apart


@pytest.fixture(scope="module")
def server():
    with TestClient(app) as c:  # runs the lifespan (pool + migrate) once
        yield c


@pytest.fixture(scope="module", autouse=True)  # autouse: the user cleanup runs even if no test asks for it
def made(server):
    """Codes of trips created in this module, deleted afterwards by their owner client.
    Then the fake users of this run (dev:<name>-<RUN>) are deleted too, so test runs leave nothing behind."""
    out: list[tuple[TestClient, str]] = []
    yield out
    for client, code in out:
        client.request("DELETE", f"/api/t/{code}", json={"confirm": code})
    with pool.connection() as c:  # sessions and per-user tools cascade; no trip of this run is left to hold them
        c.execute("DELETE FROM users WHERE line_user_id LIKE %s", (f"dev:%-{RUN}",))


def user(server, name: str) -> TestClient:
    c = TestClient(app)  # no `with`: shares the pool the server fixture opened
    r = c.post("/api/auth/dev", json={"name": f"{name}-{RUN}"})
    assert r.status_code == 200, r.text
    return c


def ok(r, status=200):
    assert r.status_code == status, f"{r.status_code} {r.text}"
    return r.json()


def new_trip(made, client, name, player="me", gender="m", size=5):
    """Create a trip, then the creator joins it like any friend (creating no longer adds a player)."""
    code = ok(client.post("/api/trips", json={"name": name, "size": size}))["code"]
    made.append((client, code))
    ok(client.post(f"/api/t/{code}/join", json={"name": player, "gender": gender}))
    return code


@pytest.fixture(scope="module")
def world(server, made):
    """Trip A: owner Ann + player Bob. Trip B: owner Cat + player Dan."""
    ann, bob, cat, dan = (user(server, n) for n in ("ann", "bob", "cat", "dan"))
    a = new_trip(made, ann, "Trip A", player="Ann", gender="f")
    b = new_trip(made, cat, "Trip B", player="Cat", gender="f")
    ok(bob.post(f"/api/t/{a}/join", json={"name": "Bob", "gender": "m"}))
    ok(dan.post(f"/api/t/{b}/join", json={"name": "Dan", "gender": "m"}))
    return dict(ann=ann, bob=bob, cat=cat, dan=dan, a=a, b=b)


def state(c, code):
    return ok(c.get(f"/api/t/{code}/state"))


# ---------- sign-in & trips ----------

def test_needs_sign_in(server, world):
    anon = TestClient(app)
    assert anon.get(f"/api/t/{world['a']}/state").status_code == 401
    assert anon.post("/api/trips", json={"name": "x"}).status_code == 401
    assert anon.get("/api/me").status_code == 401


def test_trip_info_and_unknown_code(world):
    assert ok(world["bob"].get(f"/api/t/{world['a']}"))["name"] == "Trip A"
    assert world["bob"].get("/api/t/nope0000/state").status_code == 404


def test_creator_is_owner_and_player(world):
    s = state(world["ann"], world["a"])
    assert s["is_owner"] and s["is_admin"]
    assert s["me"]["name"] == "Ann"
    s = state(world["bob"], world["a"])
    assert not s["is_admin"] and s["me"]["name"] == "Bob"
    assert "admin" not in s


def test_me_lists_only_own_trips(world):
    codes = {t["code"] for t in ok(world["bob"].get("/api/me"))["trips"]}
    assert world["a"] in codes and world["b"] not in codes


def test_me_has_line_sub(world):
    """The page compares it with the LINE account of the browser to refresh a changed name / picture."""
    assert ok(world["bob"].get("/api/me"))["user"]["lineSub"] == f"dev:bob-{RUN}"


def test_players_are_per_trip(world):
    names = {p["name"] for p in state(world["cat"], world["b"])["players"]}
    assert names == {"Cat", "Dan"}
    # same name may exist in another trip, but not twice in one
    eve = user(world["ann"], "eve")
    ok(eve.post(f"/api/t/{world['b']}/join", json={"name": "Eve", "gender": "f"}))
    assert eve.post(f"/api/t/{world['a']}/join", json={"name": "Bob", "gender": "f"}).status_code == 409
    ok(world["cat"].delete(f"/api/t/{world['b']}/players/{state(eve, world['b'])['me']['id']}"))


def test_join_twice_refused(world):
    assert world["bob"].post(f"/api/t/{world['a']}/join", json={"name": "Bob2", "gender": "m"}).status_code == 409


def test_trip_quota(server, made):
    heavy = user(server, "heavy")
    for i in range(3):
        new_trip(made, heavy, f"q{i}")
    assert heavy.post("/api/trips", json={"name": "q4"}).status_code == 409


def test_size_order_covers_every_role():
    from app.main import SIZE_ORDER, limits, roles_json
    assert sorted(SIZE_ORDER) == sorted(r["id"] for r in roles_json())
    assert len(SIZE_ORDER) >= limits("default")["players"]


def test_new_trip_sized_and_creator_not_yet_playing(server, made):
    c = user(server, "lazy")
    assert c.post("/api/trips", json={"name": "too big", "size": 16}).status_code == 422  # tier cap: 15
    code = ok(c.post("/api/trips", json={"name": "three", "size": 3}))["code"]
    made.append((c, code))
    s = state(c, code)
    assert s["is_owner"] and s["me"] is None and s["players"] == []
    assert s["score_range"] == 3 and s["free_slots"] == 3
    assert sorted(r["id"] for r in s["roles"] if r["enabled"]) == ["guide", "loan", "rider"]
    assert all(r["count"] == 1 for r in s["roles"] if r["enabled"])
    # nobody in the trip yet: a poll can be drafted but not opened (it could never close)
    pid = ok(c.post(f"/api/t/{code}/polls", json={"title": "x"}))["id"]
    for n in ("a", "b"):
        ok(c.post(f"/api/t/{code}/polls/{pid}/options", json={"name": n}))
    assert c.post(f"/api/t/{code}/polls/{pid}/open").status_code == 409
    ok(c.delete(f"/api/t/{code}/polls/{pid}"))
    # the creator then joins like a friend, avoid list included
    ok(c.post(f"/api/t/{code}/join", json={"name": "Me", "gender": "f", "avoid": ["guide", "loan"]}))
    assert state(c, code)["me"]["role_id"] == "rider"


def test_trip_holds_at_most_15_players(server, made):
    boss = user(server, "boss")
    code = new_trip(made, boss, "big", player="P0")
    ok(boss.post(f"/api/t/{code}/roles/preset", json={"preset": "all"}))  # plenty of role slots
    for i in range(1, 15):
        ok(user(server, f"p{i}").post(f"/api/t/{code}/join", json={"name": f"P{i}", "gender": "m"}))
    r = user(server, "p15").post(f"/api/t/{code}/join", json={"name": "P15", "gender": "m"})
    assert r.status_code == 409 and "เต็ม" in r.json()["detail"]


# ---------- admin rights ----------

def test_player_is_not_admin(world):
    a = world["a"]
    assert world["bob"].post(f"/api/t/{a}/polls", json={"title": "x"}).status_code == 403
    assert world["bob"].patch(f"/api/t/{a}", json={"name": "hacked"}).status_code == 403
    assert world["bob"].post(f"/api/t/{a}/roles/shuffle").status_code == 403


def test_owner_of_other_trip_is_not_admin_here(world):
    assert world["cat"].post(f"/api/t/{world['a']}/polls", json={"title": "x"}).status_code == 403


def test_add_and_remove_admin(world):
    a, bob_uid = world["a"], None
    s = state(world["ann"], a)
    bob_uid = next(p["user_id"] for p in s["admin"]["promotable"] if p["name"] == "Bob")
    assert world["bob"].post(f"/api/t/{a}/admins", json={"user_id": bob_uid}).status_code == 403  # not owner
    ok(world["ann"].post(f"/api/t/{a}/admins", json={"user_id": bob_uid}))
    assert state(world["bob"], a)["is_admin"]
    # Dan is not in trip A: can't be made admin of it
    dan_uid = ok(world["dan"].get("/api/me"))["user"]["id"]
    assert world["ann"].post(f"/api/t/{a}/admins", json={"user_id": dan_uid}).status_code == 404
    ok(world["ann"].delete(f"/api/t/{a}/admins/{bob_uid}"))
    assert not state(world["bob"], a)["is_admin"]


# ---------- polls: flow + cross-trip ids ----------

def make_open_poll(owner, code, title="where to eat"):
    pid = ok(owner.post(f"/api/t/{code}/polls", json={"title": title}))["id"]
    ok(owner.post(f"/api/t/{code}/polls/{pid}/options", json={"name": "A"}))
    ok(owner.post(f"/api/t/{code}/polls/{pid}/options", json={"name": "B"}))
    ok(owner.post(f"/api/t/{code}/polls/{pid}/open"))
    return pid, [o["id"] for o in state(owner, code)["current"]["options"]]


def test_poll_flow_and_isolation(world):
    a, b = world["a"], world["b"]
    pa, opts_a = make_open_poll(world["ann"], a)
    pb, opts_b = make_open_poll(world["cat"], b)

    # Cat (owner of B) can't touch A's poll / options through B's code, nor directly
    for path in (f"/api/t/{b}/polls/{pa}/close", f"/api/t/{b}/polls/{pa}/open"):
        assert world["cat"].post(path).status_code == 404
    assert world["cat"].patch(f"/api/t/{b}/polls/{pa}", json={"title": "x"}).status_code == 404
    assert world["cat"].patch(f"/api/t/{b}/options/{opts_a[0]}", json={"name": "x"}).status_code == 404
    assert world["cat"].delete(f"/api/t/{b}/options/{opts_a[0]}").status_code == 404
    assert world["cat"].post(f"/api/t/{b}/polls/{pa}/options", json={"name": "x"}).status_code == 404
    assert world["cat"].get(f"/api/t/{b}/options/{opts_a[0]}/photo").status_code == 404
    # Dan (player of B) can't vote an A option through B
    assert world["dan"].post(f"/api/t/{b}/vote", json={"option_id": opts_a[0]}).status_code == 409
    # Dan is not a player of A
    assert world["dan"].post(f"/api/t/{a}/vote", json={"option_id": opts_a[0]}).status_code == 403

    # B's state shows nothing of A
    sb = state(world["cat"], b)
    assert sb["current"]["id"] == pb and sb["current"]["title"] == "where to eat"
    assert {o["id"] for o in sb["current"]["options"]} == set(opts_b)

    # everyone in A votes -> A closes by itself, B stays open
    ok(world["ann"].post(f"/api/t/{a}/vote", json={"option_id": opts_a[0]}))
    ok(world["bob"].post(f"/api/t/{a}/vote", json={"option_id": opts_a[1]}))
    sa = state(world["ann"], a)
    assert sa["current"] is None and sa["history"][0]["id"] == pa
    assert sa["history"][0]["reveal"]["total"] == 2
    assert state(world["cat"], b)["current"]["status"] == "open"

    ok(world["dan"].post(f"/api/t/{b}/vote", json={"option_id": opts_b[0]}))
    ok(world["cat"].post(f"/api/t/{b}/vote", json={"option_id": opts_b[0]}))
    assert state(world["cat"], b)["history"]


# ---------- bill: flow + cross-trip ids ----------

def ids(c, code):
    return {p["name"]: p["id"] for p in state(c, code)["players"]}


def clear_bill(c, code):
    """There is no "clear the bill" button: the receiver un-marks paid transfers, then the expenses are deleted."""
    bill = ok(c.get(f"/api/t/{code}/bill"))
    for tr in bill["transfers"]:
        if tr["paid"]:
            ok(c.post(f"/api/t/{code}/bill/paid", json={"from_id": tr["from"], "to_id": tr["to"], "on": False}))
    for e in bill["expenses"]:
        ok(c.delete(f"/api/t/{code}/expenses/{e['id']}"))
    assert ok(c.get(f"/api/t/{code}/bill"))["expenses"] == []


def test_bill_flow_and_isolation(world):
    a, b = world["a"], world["b"]
    pa, pb = ids(world["ann"], a), ids(world["cat"], b)

    # payer or sharer from another trip is refused
    bad = {"title": "x", "amount": 1000, "payer_id": pb["Dan"], "mode": "equal", "shares": {pa["Ann"]: 1}}
    assert world["ann"].post(f"/api/t/{a}/expenses", json=bad).status_code == 400
    bad = {"title": "x", "amount": 1000, "payer_id": pa["Ann"], "mode": "equal", "shares": {pb["Dan"]: 1}}
    assert world["ann"].post(f"/api/t/{a}/expenses", json=bad).status_code == 400

    exp = {"title": "dinner", "amount": 1001, "payer_id": pa["Ann"], "mode": "equal",
           "shares": {pa["Ann"]: 1, pa["Bob"]: 1}}
    eid = ok(world["bob"].post(f"/api/t/{a}/expenses", json=exp))["id"]

    # B can't see, edit, delete or read the receipt of A's expense
    assert ok(world["cat"].get(f"/api/t/{b}/bill"))["expenses"] == []
    assert world["cat"].put(f"/api/t/{b}/expenses/{eid}", json=exp).status_code == 404
    assert world["cat"].delete(f"/api/t/{b}/expenses/{eid}").status_code == 404
    assert world["cat"].get(f"/api/t/{b}/expenses/{eid}/receipt").status_code == 404
    # not in trip A at all
    assert world["dan"].get(f"/api/t/{a}/bill").status_code == 403

    bill = ok(world["ann"].get(f"/api/t/{a}/bill"))
    assert bill["total"] == 1001
    ok(world["ann"].post(f"/api/t/{a}/bill/confirm", json={"on": True}))
    ok(world["bob"].post(f"/api/t/{a}/bill/confirm", json={"on": True}))
    bill = ok(world["ann"].get(f"/api/t/{a}/bill"))
    assert bill["all_confirmed"]
    [tr] = bill["transfers"]
    assert tr["from"] == pa["Bob"] and tr["to"] == pa["Ann"]

    # only the receiver marks it paid; a payment between B's players can't be written into A
    pay = {"from_id": tr["from"], "to_id": tr["to"], "amount": tr["amount"], "on": True}
    assert world["bob"].post(f"/api/t/{a}/bill/paid", json=pay).status_code == 403
    # an admin can't press it for someone else either (Ann owns trip A; here Bob would be the receiver)
    for_bob = {"from_id": pa["Ann"], "to_id": pa["Bob"], "amount": 1, "on": True}
    assert world["ann"].post(f"/api/t/{a}/bill/paid", json=for_bob).status_code == 403
    cross = {"from_id": pb["Dan"], "to_id": pa["Ann"], "amount": 1, "on": True}  # Ann receives, Dan is in B
    assert world["ann"].post(f"/api/t/{a}/bill/paid", json=cross).status_code == 400
    # the client's amount is ignored: the server stores its own transfer amount
    ok(world["ann"].post(f"/api/t/{a}/bill/paid", json={**pay, "amount": 1}))
    assert ok(world["ann"].get(f"/api/t/{a}/bill"))["transfers"][0]["paid"]
    # a pair that isn't a suggested transfer is refused
    assert world["bob"].post(f"/api/t/{a}/bill/paid", json=for_bob).status_code == 409

    assert world["ann"].delete(f"/api/t/{a}/expenses/{eid}").status_code == 409, "paid marks lock the bill"
    assert world["ann"].post(f"/api/t/{a}/bill/reset").status_code in (404, 405), "no clear-the-bill endpoint"
    clear_bill(world["ann"], a)


def test_bill_big_amounts(world):
    """Satang as integers: 10M baht per expense, transfers past int4 (~21.4M baht) still work."""
    b = world["b"]
    pb = ids(world["cat"], b)
    exp = {"title": "villa", "amount": 10_000_000_00, "payer_id": pb["Cat"], "mode": "custom",
           "shares": {pb["Dan"]: 10_000_000_00}}
    assert world["cat"].post(f"/api/t/{b}/expenses", json={**exp, "amount": 10_000_000_01}).status_code == 422
    for _ in range(3):
        ok(world["cat"].post(f"/api/t/{b}/expenses", json=exp))
    for who in ("cat", "dan"):
        ok(world[who].post(f"/api/t/{b}/bill/confirm", json={"on": True}))
    bill = ok(world["cat"].get(f"/api/t/{b}/bill"))
    assert bill["total"] == 30_000_000_00
    [tr] = bill["transfers"]
    assert tr["from"] == pb["Dan"] and tr["to"] == pb["Cat"] and tr["amount"] == 30_000_000_00
    ok(world["cat"].post(f"/api/t/{b}/bill/paid", json={"from_id": tr["from"], "to_id": tr["to"], "on": True}))
    assert ok(world["cat"].get(f"/api/t/{b}/bill"))["transfers"][0]["paid"]
    clear_bill(world["cat"], b)


# ---------- roles: shuffle ----------

def test_shuffle_roles(server, made):
    """Roles are dealt out again among the same players; nobody is removed and the bill is untouched."""
    hal, ivy = user(server, "hal"), user(server, "ivy")
    s_ = new_trip(made, hal, "Trip S", player="Hal", gender="m")
    assert hal.post(f"/api/t/{s_}/roles/shuffle").status_code == 409, "one player: nothing to swap"
    ok(ivy.post(f"/api/t/{s_}/join", json={"name": "Ivy", "gender": "f"}))
    ps = ids(hal, s_)
    exp = {"title": "x", "amount": 100, "payer_id": ps["Hal"], "mode": "equal", "shares": {ps["Hal"]: 1, ps["Ivy"]: 1}}
    ok(hal.post(f"/api/t/{s_}/expenses", json=exp))  # a bill no longer blocks the roles

    def mine():  # roles are private: each player sees only their own
        return {c: state(c, s_)["me"] for c in (hal, ivy)}
    ok(ivy.post(f"/api/t/{s_}/flip"))
    before = mine()
    assert ivy.post(f"/api/t/{s_}/roles/shuffle").status_code == 403, "admins only"
    assert ok(hal.post(f"/api/t/{s_}/roles/shuffle"))["changed"] == 2
    after = mine()
    assert {c: m["id"] for c, m in after.items()} == {c: m["id"] for c, m in before.items()}, "same players"
    assert after[hal]["role_id"] == before[ivy]["role_id"] and after[ivy]["role_id"] == before[hal]["role_id"]
    assert not after[ivy]["flipped"], "a changed card turns face down"
    assert len(ok(hal.get(f"/api/t/{s_}/bill"))["expenses"]) == 1

    pid = ok(hal.post(f"/api/t/{s_}/polls", json={"title": "กินอะไรดี"}))["id"]
    for n in ("A", "B"):
        ok(hal.post(f"/api/t/{s_}/polls/{pid}/options", json={"name": n}))
    ok(hal.post(f"/api/t/{s_}/polls/{pid}/open"))
    assert hal.post(f"/api/t/{s_}/roles/shuffle").status_code == 409, "never mid-vote: the weights would change"


# ---------- สรุปทริป: donation card ----------

def test_donate(server, made, monkeypatch):
    eve, fay = user(server, "eve"), user(server, "fay")
    d = new_trip(made, eve, "Trip D", player="Eve", gender="f")
    ok(fay.post(f"/api/t/{d}/join", json={"name": "Fay", "gender": "f"}))
    pd = ids(eve, d)
    exp = {"title": "x", "amount": 100, "payer_id": pd["Eve"], "mode": "equal", "shares": {pd["Eve"]: 1, pd["Fay"]: 1}}
    for _ in range(2):
        ok(eve.post(f"/api/t/{d}/expenses", json=exp))
    for c in (eve, fay):
        ok(c.post(f"/api/t/{d}/bill/confirm", json={"on": True}))
    assert ok(eve.get(f"/api/t/{d}/bill"))["donate"] is None, "needs at least 3 expenses (or 3 opened polls)"
    # the endpoints follow the card: nothing to answer or scan before it shows
    assert eve.post(f"/api/t/{d}/donate", json={"answer": "yes"}).status_code == 404
    assert eve.get(f"/api/t/{d}/donate/qr.svg?a=2000").status_code == 404
    ok(eve.post(f"/api/t/{d}/expenses", json=exp))  # 3 expenses, but adding one voids every confirmation
    assert ok(eve.get(f"/api/t/{d}/bill"))["donate"] is None, "only once everyone confirmed the bill"
    ok(eve.post(f"/api/t/{d}/bill/confirm", json={"on": True}))
    assert ok(eve.get(f"/api/t/{d}/bill"))["donate"] is None, "Fay hasn't confirmed yet"
    ok(fay.post(f"/api/t/{d}/bill/confirm", json={"on": True}))

    don = ok(eve.get(f"/api/t/{d}/bill"))["donate"]
    assert don["players"] == 2 and don["amount"] == 2000 and don["answer"] is None
    assert ok(fay.get(f"/api/t/{d}/bill"))["donate"] == don, "every player sees it, not only admins"
    qr = fay.get(don["qr"])
    assert qr.status_code == 200 and "<svg" in qr.text and "xmlns" in qr.text
    for bad in (0, 1500, 10_000_00):  # not a multiple of 10 baht / above the trip's player cap
        assert fay.get(f"/api/t/{d}/donate/qr.svg?a={bad}").status_code == 400
    outsider = user(server, "gus")
    assert outsider.get(don["qr"]).status_code == 403
    assert outsider.post(f"/api/t/{d}/donate", json={"answer": "yes"}).status_code == 403

    total = ok(eve.get(f"/api/t/{d}/bill"))["total"]
    ok(fay.post(f"/api/t/{d}/donate", json={"answer": "later"}))
    assert ok(eve.get(f"/api/t/{d}/bill"))["donate"]["answer"] == "later", "the card stays after an answer"
    ok(eve.post(f"/api/t/{d}/donate", json={"answer": "yes"}))  # "later" can still become "yes"
    bill = ok(eve.get(f"/api/t/{d}/bill"))
    assert bill["donate"]["answer"] == "yes"
    assert bill["total"] == total and bill["all_confirmed"], "answering doesn't touch the bill"
    for ans in ("yes", "later"):
        assert fay.post(f"/api/t/{d}/donate", json={"answer": ans}).status_code == 409, "yes is final"

    monkeypatch.setattr("app.main.PROMPTPAY_ID", "")  # the kill switch: env removed
    assert ok(eve.get(f"/api/t/{d}/bill"))["donate"] is None
    assert eve.get(don["qr"]).status_code == 404


def test_promptpay_payload():
    from app.main import _promptpay_phone, promptpay_payload
    # whole payload, CRC included (CRC-16/CCITT-FALSE, its check value for "123456789" is 29B1)
    assert promptpay_payload("0800000000", 2000) == (
        "00020101021229370016A000000677010111011300668000000005303764540520.005802TH63043639")
    assert "540550.50" in promptpay_payload("0800000000", 5050)
    assert _promptpay_phone("+66 80-000-0000") == "0800000000"
    assert _promptpay_phone("1234567890123") == ""  # not a mobile number: card off


# ---------- roles ----------

def test_roles_are_per_trip(world):
    a, b = world["a"], world["b"]
    ok(world["ann"].patch(f"/api/t/{a}/roles/doctor", json={"enabled": True, "count": 3}))
    ra = {r["id"]: r for r in state(world["ann"], a)["roles"]}
    rb = {r["id"]: r for r in state(world["cat"], b)["roles"]}
    assert ra["doctor"]["enabled"] and ra["doctor"]["count"] == 3
    assert not rb["doctor"]["enabled"]


def test_only_own_score_today(world):
    """Today's score is sent for your own role only, admins included; everyone gets the defaults."""
    for who in ("ann", "bob"):
        st = state(world[who], world["a"])
        scored = [r["id"] for r in st["roles"] if r["score"] is not None]
        assert scored == [st["me"]["role_id"]]
        assert st["score_mode"] == "random"  # new trips draw daily scores
        assert isinstance(next(r for r in st["roles"] if r["id"] == st["me"]["role_id"])["score"], int)
        assert all("fixed_score" in r for r in st["roles"])


def test_score_range_locked_while_poll_open(server, made):
    """Random mode: the range sets the daily draw, so it can't change mid-vote. Fixed mode: just a headcount."""
    jo, kim = user(server, "jo"), user(server, "kim")
    code = new_trip(made, jo, "Trip R", player="Jo", gender="m")
    ok(kim.post(f"/api/t/{code}/join", json={"name": "Kim", "gender": "f"}))

    def mark_today():
        """Stamp today's scores with 99 (outside any range): still 99 later means they were not redrawn."""
        with pool.connection() as c:
            c.execute("""UPDATE daily_scores SET score = 99 WHERE day = (now() AT TIME ZONE 'Asia/Bangkok')::date
                         AND trip_id = (SELECT id FROM trips WHERE code = %s)""", (code,))

    def marked() -> bool:
        with pool.connection() as c:
            return c.execute("""SELECT bool_and(score = 99) AS x FROM daily_scores
                                WHERE day = (now() AT TIME ZONE 'Asia/Bangkok')::date
                                  AND trip_id = (SELECT id FROM trips WHERE code = %s)""", (code,)).fetchone()["x"]

    state(jo, code)  # draws today's scores
    mark_today()
    ok(jo.patch(f"/api/t/{code}", json={"score_range": 8}))  # no poll open: allowed, and redrawn
    st = state(jo, code)
    assert st["score_range"] == 8 and not marked()
    assert all(-4 <= r["score"] <= 8 for r in st["roles"] if r["score"] is not None), "drawn in -N + N/2 .. N"

    make_open_poll(jo, code)
    mark_today()
    r = jo.patch(f"/api/t/{code}", json={"name": "Renamed", "score_range": 10})
    assert r.status_code == 409, r.text
    st = state(jo, code)
    assert st["score_range"] == 8 and st["trip"]["name"] == "Trip R", "refused PATCH saves nothing"
    assert marked(), "mid-vote weights untouched"
    ok(jo.patch(f"/api/t/{code}", json={"score_range": 8}))  # same value: no-op, no redraw
    ok(jo.patch(f"/api/t/{code}", json={"name": "Trip R2"}))  # other fields still editable
    assert marked()

    with pool.connection() as c:  # fixed mode, set directly: switching mode mid-vote is refused by design
        c.execute("UPDATE trips SET score_mode = 'fixed' WHERE code = %s", (code,))
    ok(jo.patch(f"/api/t/{code}", json={"score_range": 10}))  # fixed: range is only the headcount
    assert state(jo, code)["score_range"] == 10 and marked()


def test_kick_player_of_other_trip(world):
    dan_id = state(world["dan"], world["b"])["me"]["id"]
    assert world["ann"].delete(f"/api/t/{world['a']}/players/{dan_id}").status_code == 404
    assert state(world["dan"], world["b"])["me"] is not None


def test_delete_trip_owner_only(server, made):
    own, other = user(server, "own"), user(server, "other")
    code = ok(own.post("/api/trips", json={"name": "tmp"}))["code"]
    ok(other.post(f"/api/t/{code}/join", json={"name": "P", "gender": "f"}))
    assert other.request("DELETE", f"/api/t/{code}", json={"confirm": code}).status_code == 403
    assert own.request("DELETE", f"/api/t/{code}", json={"confirm": "wrong"}).status_code == 400
    ok(own.request("DELETE", f"/api/t/{code}", json={"confirm": code}))
    assert own.get(f"/api/t/{code}").status_code == 404


# ---------- avoid roles (docs/spec/avoid-roles.md) ----------

def test_avoid_roles(server, made):
    own = user(server, "avo")
    code = new_trip(made, own, "avoid", player="O")  # p5 preset: guide, loan, rider, photo, foodie, 1 slot each
    held = state(own, code)["me"]["role_id"]
    free = [r for r in ("guide", "loan", "rider", "photo", "foodie") if r != held]
    p = user(server, "avp")
    # bad input: 3 roles, duplicates, a role that is off
    assert p.post(f"/api/t/{code}/join", json={"name": "P", "gender": "m", "avoid": free[:3]}).status_code == 422
    assert p.post(f"/api/t/{code}/join", json={"name": "P", "gender": "m", "avoid": [free[0], free[0]]}).status_code == 422
    assert p.post(f"/api/t/{code}/join", json={"name": "P", "gender": "m", "avoid": ["doctor"]}).status_code == 422
    ok(p.post(f"/api/t/{code}/join", json={"name": "P", "gender": "m", "avoid": free[:2]}))
    assert state(p, code)["me"]["role_id"] not in free[:2]
    ok(user(server, "avr").post(f"/api/t/{code}/join", json={"name": "R", "gender": "m"}))
    # two free slots left (the owner sees which); ruling out both is refused and adds nobody
    held = state(own, code)["admin"]["held"]
    left = [r for r in ("guide", "loan", "rider", "photo", "foodie") if r not in held]
    assert len(left) == 2
    q = user(server, "avq")
    assert q.post(f"/api/t/{code}/join", json={"name": "Q", "gender": "f", "avoid": left}).status_code == 409
    assert state(q, code)["me"] is None
    ok(q.post(f"/api/t/{code}/join", json={"name": "Q", "gender": "f", "avoid": left[:1]}))
    assert state(q, code)["me"]["role_id"] == left[1]


# ---------- my tools (docs/spec/trip-tools.md) ----------

def test_my_tools_private_per_user_and_trip(world):
    a, ann, bob = world["a"], world["ann"], world["bob"]
    m = ok(ann.get(f"/api/t/{a}/mine"))
    assert m["expenses"] == [] and len(m["checklist"]) > 20 and m["currency"] in ("THB", *m["currencies"])
    x = ok(ann.post(f"/api/t/{a}/mine/expenses",
                    json={"title": "ราเมน", "amount": "1280", "currency": "JPY", "rate": "0.23", "category": "กิน"}))
    assert x["thb"] == 29440
    x = ok(ann.put(f"/api/t/{a}/mine/expenses/{x['id']}",
                   json={"title": "ราเมน 2", "amount": "2000", "currency": "JPY", "rate": "0.23", "category": "กิน"}))
    assert x["thb"] == 46000 and x["title"] == "ราเมน 2"
    assert bob.put(f"/api/t/{a}/mine/expenses/{x['id']}",
                   json={"title": "x", "amount": "1", "currency": "THB", "rate": "1", "category": "กิน"}).status_code == 404
    t = ok(ann.post(f"/api/t/{a}/mine/expenses",
                    json={"title": "กาแฟ", "amount": "95.5", "currency": "THB", "rate": "9", "category": "กิน"}))
    assert t["thb"] == 9550  # baht ignores the rate
    assert ok(ann.get(f"/api/t/{a}/mine"))["currency"] == "THB"  # last saved
    # bob sees none of ann's rows and can't touch them; cat isn't in trip A
    assert ok(bob.get(f"/api/t/{a}/mine"))["expenses"] == []
    assert bob.delete(f"/api/t/{a}/mine/expenses/{x['id']}").status_code == 404
    assert world["cat"].get(f"/api/t/{a}/mine").status_code == 403
    item = ok(ann.post(f"/api/t/{a}/mine/checklist", json={"category": "ยา", "label": "ยาดม"}))
    ok(ann.patch(f"/api/t/{a}/mine/checklist/{item['id']}", json={"done": True}))
    starter = ok(ann.get(f"/api/t/{a}/mine"))["checklist"][0]
    assert ann.delete(f"/api/t/{a}/mine/checklist/{starter['id']}").status_code == 404  # starter items stay
    assert bob.patch(f"/api/t/{a}/mine/checklist/{item['id']}", json={"done": False}).status_code == 404
    ok(ann.post(f"/api/t/{a}/mine/checklist/clear"))
    assert not any(i["done"] for i in ok(ann.get(f"/api/t/{a}/mine"))["checklist"])
    ok(ann.delete(f"/api/t/{a}/mine/checklist/{item['id']}"))
    ok(ann.delete(f"/api/t/{a}/mine/expenses/{x['id']}"))
    ok(ann.delete(f"/api/t/{a}/mine/expenses/{t['id']}"))
    for bad in ({"amount": "1.234"}, {"currency": "XYZ"}, {"category": "x"}, {"amount": "0"}):
        body = {"title": "x", "amount": "1", "currency": "THB", "rate": "1", "category": "กิน", **bad}
        assert ann.post(f"/api/t/{a}/mine/expenses", json=body).status_code == 422


# ---------- option photos in S3 (docs/spec/option-photos-s3.md) ----------

PNG = bytes.fromhex(  # 1x1 transparent PNG
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d49444154789c6360000002000154a24f5d0000000049454e44ae426082")


def option_row(oid):
    from app.main import pool
    with pool.connection() as c:
        return c.execute("SELECT photo_key, photo, photo_rev FROM options WHERE id = %s", (oid,)).fetchone()


def in_s3(key):
    from app import storage
    return storage.get(key) is not None  # get() gives None for a missing file


def add_opt(client, code, pid, name):
    ok(client.post(f"/api/t/{code}/polls/{pid}/options", json={"name": name}))
    return next(o["id"] for o in state(client, code)["current"]["options"] if o["name"] == name)


def draft_with_photo(client, code, title="photos"):
    pid = ok(client.post(f"/api/t/{code}/polls", json={"title": title}))["id"]
    oid = add_opt(client, code, pid, "A")
    ok(client.put(f"/api/t/{code}/options/{oid}/photo", content=PNG, headers={"content-type": "image/png"}))
    key = option_row(oid)["photo_key"]
    assert key and in_s3(key)
    return pid, oid, key


def test_option_photos_live_in_s3(server, made):
    from app import storage
    if not storage.enabled():
        pytest.skip("S3 not configured")
    eve, fay = user(server, "eve"), user(server, "fay")
    code = new_trip(made, eve, "Photo trip")
    ok(fay.post(f"/api/t/{code}/join", json={"name": "Fay", "gender": "f"}))
    assert state(eve, code)["admin"]["uploads"] is True

    pid, oid, key = draft_with_photo(eve, code)
    assert key.startswith(f"photos/trip={code}/poll={pid}/option={oid}/") and key.endswith(".png")
    row = option_row(oid)
    assert row["photo"] is None and row["photo_rev"] == 1
    url = next(o for o in state(eve, code)["current"]["options"] if o["id"] == oid)["photo"]
    assert url.endswith("?v=1")
    r = eve.get(url)
    assert r.status_code == 200 and r.content == PNG and r.headers["content-type"] == "image/png"
    # players can't upload; wrong type / empty refused
    assert fay.put(f"/api/t/{code}/options/{oid}/photo", content=PNG,
                   headers={"content-type": "image/png"}).status_code == 403
    assert eve.put(f"/api/t/{code}/options/{oid}/photo", content=b"x",
                   headers={"content-type": "image/gif"}).status_code == 415

    # replacing drops the old file
    ok(eve.put(f"/api/t/{code}/options/{oid}/photo", content=PNG, headers={"content-type": "image/png"}))
    new = option_row(oid)
    assert new["photo_key"] != key and new["photo_rev"] == 2 and not in_s3(key) and in_s3(new["photo_key"])

    # legacy bytea row still served until the move script runs
    oid2 = add_opt(eve, code, pid, "B")
    from app.main import pool
    with pool.connection() as c:
        c.execute("UPDATE options SET photo = %s, photo_mime = 'image/png', photo_rev = 1 WHERE id = %s", (PNG, oid2))
    assert next(o for o in state(eve, code)["current"]["options"] if o["id"] == oid2)["photo"]
    assert eve.get(f"/api/t/{code}/options/{oid2}/photo?v=1").content == PNG

    # delete option -> file gone
    ok(eve.delete(f"/api/t/{code}/options/{oid}"))
    assert not in_s3(new["photo_key"])
    # delete draft poll -> its files gone (uploading over the legacy row also clears its bytea)
    ok(eve.put(f"/api/t/{code}/options/{oid2}/photo", content=PNG, headers={"content-type": "image/png"}))
    row2 = option_row(oid2)
    assert row2["photo"] is None and row2["photo_key"]
    ok(eve.delete(f"/api/t/{code}/polls/{pid}"))
    key3 = row2["photo_key"]
    pid4, _, key4 = draft_with_photo(eve, code, "photos 3")  # no "clear all polls" any more: one poll at a time
    ok(eve.delete(f"/api/t/{code}/polls/{pid4}"))
    assert not in_s3(key3) and not in_s3(key4)
    # delete trip -> its files gone
    _, _, key5 = draft_with_photo(eve, code, "photos 4")
    ok(eve.request("DELETE", f"/api/t/{code}", json={"confirm": code}))
    assert not in_s3(key5)


def _swap_key_while_deleting(client, code, oid, delete_url):
    """Hold the option row like an upload's commit step would, start a delete that has to wait for it, then
    commit a new photo key. The delete must clean up the NEW key (it was uploaded after the delete began)."""
    import threading
    import time

    import psycopg
    from app import storage
    from app.main import SCHEMA, conninfo
    from psycopg import sql

    new_key = f"photos/trip={code}/race-{uuid.uuid4().hex[:6]}.png"
    storage.put(new_key, PNG, "image/png")
    res = {}
    with psycopg.connect(conninfo(), prepare_threshold=None) as c:
        c.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(SCHEMA)))
        c.execute("SELECT 1 FROM options WHERE id = %s FOR UPDATE", (oid,))
        th = threading.Thread(target=lambda: res.setdefault("r", client.delete(delete_url)))
        th.start()
        time.sleep(1.5)  # the delete request is now blocked on our row lock
        c.execute("UPDATE options SET photo_key = %s WHERE id = %s", (new_key, oid))
        c.commit()
    th.join(20)
    assert res["r"].status_code == 200, res["r"].text
    return new_key


def test_option_photos_upload_landing_during_delete_leaves_no_orphan(server, made):
    from app import storage
    if not storage.enabled():
        pytest.skip("S3 not configured")
    gus = user(server, "gus")
    code = new_trip(made, gus, "Photo race")
    # delete option
    pid, oid, key = draft_with_photo(gus, code)
    new_key = _swap_key_while_deleting(gus, code, oid, f"/api/t/{code}/options/{oid}")
    assert not in_s3(new_key), "file uploaded while the option was being deleted was left in S3"
    ok(gus.delete(f"/api/t/{code}/polls/{pid}"))  # one unclosed poll at a time
    # delete poll
    pid, oid, key = draft_with_photo(gus, code, "race 2")
    new_key = _swap_key_while_deleting(gus, code, oid, f"/api/t/{code}/polls/{pid}")
    assert not in_s3(new_key), "file uploaded while the poll was being deleted was left in S3"


def test_move_option_photos_script(server, made):
    from app import storage
    if not storage.enabled():
        pytest.skip("S3 not configured")
    import importlib.util
    import pathlib

    import psycopg
    from app.main import SCHEMA, conninfo, pool
    from psycopg import sql
    from psycopg.rows import dict_row

    spec = importlib.util.spec_from_file_location(
        "move_option_photos", pathlib.Path(__file__).parent.parent / "scripts" / "move_option_photos.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    hal = user(server, "hal")
    code = new_trip(made, hal, "Move photos")
    pid = ok(hal.post(f"/api/t/{code}/polls", json={"title": "legacy"}))["id"]
    legacy, plain = add_opt(hal, code, pid, "L"), add_opt(hal, code, pid, "N")
    with pool.connection() as c:
        c.execute("UPDATE options SET photo = %s, photo_mime = 'image/png', photo_rev = 3 WHERE id = %s", (PNG, legacy))

    def run(apply):
        with psycopg.connect(conninfo(), row_factory=dict_row, prepare_threshold=None) as c:
            c.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(SCHEMA)))
            return mod.move(c, apply, ids=[legacy, plain])

    assert run(False) == (0, 0) and option_row(legacy)["photo"] is not None  # dry run changes nothing
    assert run(True) == (1, 0)
    row = option_row(legacy)
    assert row["photo"] is None and row["photo_rev"] == 3 and in_s3(row["photo_key"])
    assert hal.get(f"/api/t/{code}/options/{legacy}/photo?v=3").content == PNG
    assert option_row(plain)["photo_key"] is None  # option without a photo untouched
    assert run(True) == (0, 0)  # re-run is a no-op
    ok(hal.delete(f"/api/t/{code}/polls/{pid}"))
    assert not in_s3(row["photo_key"])
