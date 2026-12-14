"""Multi-trip API tests: trip isolation, roles of owner / admin / player, core poll and bill flow.

Runs against the real database in DB_SCHEMA, which must be a dev/test schema (never prod):
    DB_SCHEMA=friendtrip_uat uv run pytest
Sign-in uses the DEV_LOGIN fake-LINE endpoint. Every trip a test creates is deleted at the end.
"""

import os
import uuid

import pytest

os.environ["DEV_LOGIN"] = "1"  # before app.main is imported

from dotenv import load_dotenv  # noqa: E402

load_dotenv()
if not os.environ.get("DB_SCHEMA", "").endswith(("_uat", "_dev", "_test")):
    pytest.skip("DB_SCHEMA must end with _uat, _dev or _test", allow_module_level=True)

from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402

RUN = uuid.uuid4().hex[:6]  # keeps fake users of parallel / repeated runs apart


@pytest.fixture(scope="module")
def server():
    with TestClient(app) as c:  # runs the lifespan (pool + migrate) once
        yield c


@pytest.fixture(scope="module")
def made(server):
    """Codes of trips created in this module, deleted afterwards by their owner client."""
    out: list[tuple[TestClient, str]] = []
    yield out
    for client, code in out:
        client.request("DELETE", f"/api/t/{code}", json={"confirm": code})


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
    assert world["bob"].post(f"/api/t/{a}/roles/reset").status_code == 403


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
    ok(world["ann"].post(f"/api/t/{a}/polls/reset"))
    assert state(world["cat"], b)["history"], "resetting A's polls must not touch B"


# ---------- bill: flow + cross-trip ids ----------

def ids(c, code):
    return {p["name"]: p["id"] for p in state(c, code)["players"]}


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

    ok(world["ann"].post(f"/api/t/{a}/bill/reset"))
    assert ok(world["ann"].get(f"/api/t/{a}/bill"))["expenses"] == []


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
    ok(world["cat"].post(f"/api/t/{b}/bill/reset"))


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
