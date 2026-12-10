"""ทริปป่วน (Friend Trip): FastAPI + Postgres backend.

Behaviour reference: docs/ui/v0-draft.html (draft) + CHANGELOG.md, with docs/spec/workflow.md on top:
- players draw a role once; it carries across polls until the admin resets roles
- the admin runs one poll ("เรื่อง") at a time: draft -> open -> closed
- a poll closes and shows its result by itself once every player has voted
- role scores are re-drawn every day (Asia/Bangkok) in -N..+N; a vote keeps the score of the day it was cast
- a returning player just picks their own name

Visibility rule (CHANGELOG 1.2): other players' roles and votes never leave the
server before they are revealed, so /api/state only sends what the caller may see.
"""

import json
import os
import secrets
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import psycopg
from dotenv import load_dotenv
from fastapi import Cookie, Depends, FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, Field

from app import storage

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")  # local dev; on Render the env vars are already set (not overridden)
COOKIE = "tv_token"
# Role presets by trip size: enabled roles, one slot each. "all" = every role at its roles.json count.
PRESET5 = ["guide", "loan", "rider", "photo", "foodie"]
PRESETS = {"p5": PRESET5, "p10": PRESET5 + ["doctor", "house", "dj", "diplomat", "beggar"]}
DEFAULT_PRESET = "p5"
MAX_PHOTO = 3 * 1024 * 1024
PHOTO_TYPES = {"image/jpeg", "image/png", "image/webp"}
MIN_OPTIONS, MAX_OPTIONS = 2, 6
HISTORY_LIMIT = 20
PIN_MAX_FAILS, PIN_LOCK_MINUTES = 5, 5


def conninfo() -> str:
    return make_conninfo(
        host=os.environ["DB_HOST"],
        port=os.environ.get("DB_PORT", "5432"),
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        dbname=os.environ.get("DB_NAME", "postgres"),
        sslmode=os.environ.get("DB_SSLMODE", "require"),
    )


SCHEMA = os.environ.get("DB_SCHEMA", "friendtrip")


def _configure(conn: psycopg.Connection) -> None:
    conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(SCHEMA)))
    conn.commit()


pool = ConnectionPool(
    conninfo(),
    min_size=1,
    max_size=int(os.environ.get("DB_POOL_MAX", "5")),
    # prepare_threshold=None keeps it working behind Supabase's transaction pooler too
    kwargs={"row_factory": dict_row, "prepare_threshold": None},
    configure=_configure,
    open=False,
)


def migrate() -> None:
    with pool.connection() as c:
        c.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(SCHEMA)))
        _configure(c)
        c.execute((ROOT / "app" / "schema.sql").read_text())
        roles = json.loads((ROOT / "app" / "data" / "roles.json").read_text())["roles"]
        fresh = c.execute("SELECT NOT EXISTS (SELECT 1 FROM roles) AS x").fetchone()["x"]
        for i, r in enumerate(roles):
            c.execute(
                """INSERT INTO roles (id, name_m, name_f, count, enabled, duty, sort, fixed_score)
                   VALUES (%s,%s,%s,%s,%s,%s,%s,%s)
                   ON CONFLICT (id) DO UPDATE SET sort = EXCLUDED.sort,  -- display order follows roles.json
                       fixed_score = COALESCE(roles.fixed_score, EXCLUDED.fixed_score)  -- keep admin edits""",
                (r["id"], r["name_m"], r["name_f"], r["count"], r.get("on", True), r["duty"], i, r.get("score", 0)),
            )
        with c.cursor() as cur:
            if fresh:
                apply_preset(cur, DEFAULT_PRESET)
            # Polls left by the older admin-driven reveal flow, or that were complete before auto-close existed.
            cur.execute("UPDATE polls SET status = 'closed' WHERE status = 'reveal'")
            cur.execute("SELECT id FROM polls WHERE status = 'open'")
            for p in cur.fetchall():
                finish_if_complete(cur, p["id"])


@asynccontextmanager
async def lifespan(_: FastAPI):
    pool.open(wait=True)
    migrate()
    yield
    pool.close()


app = FastAPI(title="Friend Trip", lifespan=lifespan)


# ---------- helpers ----------

def err(status: int, msg: str) -> HTTPException:
    return HTTPException(status, msg)


def is_admin(key: str) -> bool:
    real = os.environ.get("ADMIN_KEY", "")
    return bool(real) and secrets.compare_digest(key.encode(), real.encode())


def require_admin(x_admin_key: str = Header("")) -> None:
    if not is_admin(x_admin_key):
        raise err(401, "รหัสแอดมินไม่ถูกต้อง")


def find_me(cur, token: str | None):
    try:
        tok = uuid.UUID(token or "")
    except ValueError:
        return None
    cur.execute("SELECT * FROM players WHERE token = %s", (tok,))
    return cur.fetchone()


def lock(cur, mode: str = "UPDATE") -> dict:
    """Global lock on the settings row: joins, role edits and poll transitions run one at a time."""
    cur.execute(f"SELECT * FROM room WHERE id = 1 FOR {mode}")
    return cur.fetchone()


def free_slots(cur) -> list[str]:
    """One entry per undrawn slot of each enabled role (CHANGELOG rule 2)."""
    cur.execute(
        """SELECT r.id, r.count - count(p.id) AS free
           FROM roles r LEFT JOIN players p ON p.role_id = r.id
           WHERE r.enabled GROUP BY r.id, r.sort ORDER BY r.sort"""
    )
    return [row["id"] for row in cur.fetchall() for _ in range(max(0, row["free"]))]


TODAY = "(now() AT TIME ZONE 'Asia/Bangkok')::date"


def today_scores(cur) -> tuple[str, dict[str, int]]:
    """Score per role for today: the admin's fixed scores, or (random mode) today's draw."""
    cur.execute(f"SELECT score_mode, {TODAY} AS day FROM room WHERE id = 1")
    room = cur.fetchone()
    if room["score_mode"] == "fixed":
        cur.execute("SELECT id, fixed_score FROM roles")
        return room["day"].isoformat(), {r["id"]: r["fixed_score"] or 0 for r in cur.fetchall()}
    return drawn_scores(cur)


def drawn_scores(cur) -> tuple[str, dict[str, int]]:
    """Today's random score per role, set on the first request of the day.

    New numbers are drawn only when no poll is open; while one is open, the previous
    day's scores carry over so a vote never changes weight halfway through.
    """
    cur.execute(f"SELECT EXISTS (SELECT 1 FROM daily_scores WHERE day = {TODAY}) AS x")
    if not cur.fetchone()["x"]:
        cur.execute("SELECT max(day) AS d FROM daily_scores")
        last = cur.fetchone()["d"]
        cur.execute("SELECT EXISTS (SELECT 1 FROM polls WHERE status = 'open') AS x")
        if cur.fetchone()["x"] and last:
            cur.execute(
                f"""INSERT INTO daily_scores (day, role_id, score)
                    SELECT {TODAY}, role_id, score FROM daily_scores WHERE day = %s
                    ON CONFLICT DO NOTHING""",
                (last,),
            )
        # first day ever, a carried-over set missing a role, or nothing open: draw in lo..N, lo = -N + N/2
        cur.execute(
            f"""INSERT INTO daily_scores (day, role_id, score)
                SELECT {TODAY}, r.id,
                       floor(random() * (2 * m.score_range - m.score_range / 2 + 1))::int
                       - m.score_range + m.score_range / 2
                FROM roles r CROSS JOIN room m WHERE m.id = 1
                ON CONFLICT DO NOTHING"""
        )
    cur.execute(f"SELECT {TODAY} AS day")
    day = cur.fetchone()["day"]
    cur.execute("SELECT role_id, score FROM daily_scores WHERE day = %s", (day,))
    return day.isoformat(), {r["role_id"]: r["score"] for r in cur.fetchall()}


def held_roles(cur) -> set[str]:
    return set(holders(cur))


def holders(cur) -> dict[str, int]:
    """How many players hold each role (roles nobody holds are absent)."""
    cur.execute("SELECT role_id, count(*) AS n FROM players GROUP BY role_id")
    return {r["role_id"]: r["n"] for r in cur.fetchall()}


def active_poll(cur) -> dict | None:
    cur.execute("SELECT * FROM polls WHERE status <> 'closed'")
    return cur.fetchone()


def get_poll(cur, pid: int) -> dict:
    cur.execute("SELECT * FROM polls WHERE id = %s", (pid,))
    poll = cur.fetchone()
    if not poll:
        raise err(404, "ไม่มีเรื่องนี้")
    return poll


def vote_count(cur, pid: int) -> int:
    cur.execute("SELECT count(*) AS n FROM votes WHERE poll_id = %s", (pid,))
    return cur.fetchone()["n"]


def options_editable(cur, poll: dict) -> None:
    """Adding/removing choices is allowed until the first vote (CHANGELOG rule 8)."""
    if poll["status"] not in ("draft", "open") or vote_count(cur, poll["id"]):
        raise err(409, "มีคนโหวตแล้ว เพิ่มหรือลบตัวเลือกไม่ได้")


def finish_poll(cur, pid: int) -> None:
    """Close an open poll and fix its result: shuffled card order, tie-break seed, unused role slots."""
    cur.execute("SELECT id FROM votes WHERE poll_id = %s", (pid,))
    order = [v["id"] for v in cur.fetchall()]
    secrets.SystemRandom().shuffle(order)
    cur.execute(
        """UPDATE polls SET status = 'closed', reveal_order = %s, tie_seed = %s, leftover = %s
           WHERE id = %s AND status = 'open'""",
        (order, secrets.randbelow(1000), free_slots(cur), pid),
    )


def finish_if_complete(cur, pid: int) -> None:
    """Everyone in the room has voted (and there are at least 2 players) -> close and show the result."""
    cur.execute(
        """SELECT count(*) AS players, count(v.id) AS voted FROM players p
           LEFT JOIN votes v ON v.player_id = p.id AND v.poll_id = %s""",
        (pid,),
    )
    row = cur.fetchone()
    if row["players"] >= 2 and row["voted"] == row["players"]:
        finish_poll(cur, pid)


def set_cookie(request: Request, response: Response, token) -> None:
    response.set_cookie(
        COOKIE, str(token), max_age=60 * 60 * 24 * 90, httponly=True, samesite="lax",
        secure=request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https",
    )


# ---------- public ----------

@app.get("/api/state")
def state(tv_token: str | None = Cookie(None), x_admin_key: str = Header("")):
    admin = is_admin(x_admin_key)
    with pool.connection() as c, c.cursor() as cur:
        cur.execute("SELECT score_range, score_mode FROM room WHERE id = 1")
        room = cur.fetchone()
        score_day, scores = today_scores(cur)
        cur.execute("SELECT * FROM roles ORDER BY sort")
        roles = cur.fetchall()
        cur.execute("SELECT id, token, name, gender, role_id, flipped FROM players ORDER BY created_at")
        players = cur.fetchall()
        slots = free_slots(cur)
        current = active_poll(cur)
        cur.execute("SELECT * FROM polls WHERE status = 'closed' ORDER BY id DESC LIMIT %s", (HISTORY_LIMIT,))
        closed = cur.fetchall()
        ids = [p["id"] for p in closed] + ([current["id"]] if current else [])
        cur.execute(
            """SELECT id, poll_id, name, photo_rev, photo IS NOT NULL AS has_photo
               FROM options WHERE poll_id = ANY(%s) ORDER BY pos, id""",
            (ids,),
        )
        options = {i: [] for i in ids}
        for o in cur.fetchall():
            options[o["poll_id"]].append(o)
        cur.execute("SELECT * FROM votes WHERE poll_id = ANY(%s)", (ids,))
        votes = {i: [] for i in ids}
        for v in cur.fetchall():
            votes[v["poll_id"]].append(v)

    me = next((p for p in players if tv_token and str(p["token"]) == tv_token), None)
    needed = {me["role_id"]} if me else set()

    def poll_out(p: dict | None) -> dict | None:
        if not p:
            return None
        if p["status"] == "draft" and not admin:
            return {"id": p["id"], "status": "draft"}  # players don't see the draft yet
        vs = votes[p["id"]]
        mine = next((v for v in vs if me and v["player_id"] == me["id"]), None)
        out = {
            "id": p["id"], "title": p["title"], "status": p["status"],
            "options": [
                {"id": o["id"], "name": o["name"],
                 "photo": f"/api/options/{o['id']}/photo?v={o['photo_rev']}" if o["has_photo"] else None}
                for o in options[p["id"]]
            ],
            "voted": [str(v["player_id"]) for v in vs if v["player_id"]],
            "vote_count": len(vs),
            "my_vote": mine and mine["option_id"],
            "reveal": None,
        }
        if p["status"] == "closed":  # results are only ever sent for closed polls
            by_id = {v["id"]: v for v in vs}
            order = [by_id[i] for i in p["reveal_order"] if i in by_id]
            needed.update(v["role_id"] for v in order)
            needed.update(p["leftover"])
            out["reveal"] = {
                "total": len(order),
                "shown": [
                    {"id": v["id"], "name": v["player_name"], "gender": v["gender"], "role_id": v["role_id"],
                     "weight": v["weight"], "vote": v["option_id"]}
                    for v in order
                ],
                "done": True,
                "tie_seed": p["tie_seed"],
                "leftover": p["leftover"],
            }
        return out

    cur_out, hist_out = poll_out(current), [poll_out(p) for p in closed]
    out = {
        "score_day": score_day,
        "score_range": room["score_range"],
        "score_mode": room["score_mode"],
        "free_slots": len(slots),
        "roles": [
            {**{k: r[k] for k in ("id", "name_m", "name_f", "count", "enabled", "duty", "fixed_score")},
             "score": scores.get(r["id"], 0)}
            for r in roles
            if admin or (r["enabled"] and r["count"] > 0) or r["id"] in needed
        ],
        "players": [{"id": str(p["id"]), "name": p["name"]} for p in players],
        "me": me and {
            "id": str(me["id"]), "name": me["name"], "gender": me["gender"],
            "role_id": me["role_id"], "flipped": me["flipped"],
        },
        "current": cur_out,
        "history": hist_out,
    }
    if admin:
        out["admin"] = {"held": sorted({p["role_id"] for p in players})}
    return out


class JoinIn(BaseModel):
    name: str = Field(min_length=1, max_length=12)
    gender: str = Field(pattern="^[mf]$")
    pin: int = Field(ge=0, le=99)


@app.post("/api/join")
def join(body: JoinIn, request: Request, response: Response):
    name = body.name.strip()
    if not name:
        raise err(422, "ใส่ชื่อเล่นก่อนนะ")
    with pool.connection() as c, c.cursor() as cur:
        lock(cur)  # two people can't draw the same last slot
        cur.execute("SELECT count(*) AS n, coalesce(bool_or(name = %s), false) AS taken FROM players", (name,))
        row = cur.fetchone()
        if row["taken"]:
            raise err(409, "ชื่อนี้มีคนใช้แล้ว ถ้าเป็นคุณให้กดเลือกชื่อด้านล่าง")
        slots = free_slots(cur)
        if not slots:
            raise err(409, "ไม่มีบทบาทเหลือแล้ว")
        cur.execute(
            "INSERT INTO players (name, gender, role_id, pin) VALUES (%s,%s,%s,%s) RETURNING token",
            (name, body.gender, secrets.choice(slots), body.pin),
        )
        token = cur.fetchone()["token"]
    set_cookie(request, response, token)
    return {"ok": True}


class LoginIn(BaseModel):
    player_id: uuid.UUID
    pin: int = Field(ge=0, le=99)


@app.post("/api/login")
def login(body: LoginIn, request: Request, response: Response):
    """Returning player picks their name and enters their PIN. Too many wrong PINs lock the name for a while."""
    with pool.connection() as c, c.cursor() as cur:
        cur.execute(
            "SELECT token, pin, pin_locked_until > now() AS locked FROM players WHERE id = %s FOR UPDATE",
            (body.player_id,),
        )
        row = cur.fetchone()
        if not row:
            raise err(404, "ไม่มีชื่อนี้แล้ว")
        if row["locked"]:
            raise err(429, f"ใส่ PIN ผิดหลายครั้ง ชื่อนี้ถูกล็อก {PIN_LOCK_MINUTES} นาที")
        if row["pin"] is None:
            raise err(409, "ชื่อนี้ยังไม่มี PIN ให้แอดมินลบชื่อออก แล้วเข้าห้องใหม่")
        if row["pin"] != body.pin:
            cur.execute(
                """UPDATE players SET pin_fails = pin_fails + 1,
                       pin_locked_until = CASE WHEN pin_fails + 1 >= %s
                                               THEN now() + make_interval(mins => %s) END
                   WHERE id = %s RETURNING pin_fails""",
                (PIN_MAX_FAILS, PIN_LOCK_MINUTES, body.player_id),
            )
            fails = cur.fetchone()["pin_fails"]
            if fails >= PIN_MAX_FAILS:
                cur.execute("UPDATE players SET pin_fails = 0 WHERE id = %s", (body.player_id,))
                c.commit()
                raise err(429, f"ใส่ PIN ผิด {PIN_MAX_FAILS} ครั้ง ชื่อนี้ถูกล็อก {PIN_LOCK_MINUTES} นาที")
            c.commit()  # keep the fail count even though we answer with an error
            raise err(401, f"PIN ไม่ถูกต้อง (เหลืออีก {PIN_MAX_FAILS - fails} ครั้ง)")
        cur.execute("UPDATE players SET pin_fails = 0, pin_locked_until = NULL WHERE id = %s", (body.player_id,))
    set_cookie(request, response, row["token"])
    return {"ok": True}


@app.post("/api/logout")
def logout(response: Response):
    response.delete_cookie(COOKIE)
    return {"ok": True}


@app.post("/api/flip")
def flip(tv_token: str | None = Cookie(None)):
    with pool.connection() as c, c.cursor() as cur:
        me = find_me(cur, tv_token)
        if not me:
            raise err(401, "ยังไม่ได้เข้าห้อง")
        cur.execute("UPDATE players SET flipped = true WHERE id = %s", (me["id"],))
    return {"ok": True}


class VoteIn(BaseModel):
    option_id: int


@app.post("/api/vote")
def vote(body: VoteIn, tv_token: str | None = Cookie(None)):
    with pool.connection() as c, c.cursor() as cur:
        lock(cur)  # one vote at a time, so exactly one voter sees "everyone has voted" and closes the poll
        me = find_me(cur, tv_token)
        if not me:
            raise err(401, "ยังไม่ได้เข้าห้อง")
        cur.execute(
            """SELECT o.poll_id FROM options o JOIN polls p ON p.id = o.poll_id
               WHERE o.id = %s AND p.status = 'open'""",
            (body.option_id,),
        )
        row = cur.fetchone()
        if not row:
            raise err(409, "เรื่องนี้ปิดโหวตแล้ว หรือไม่มีตัวเลือกนี้")
        _, scores = today_scores(cur)
        cur.execute(
            """INSERT INTO votes (poll_id, player_id, option_id, weight, role_id, player_name, gender)
               VALUES (%s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (poll_id, player_id) DO NOTHING""",
            (row["poll_id"], me["id"], body.option_id, scores.get(me["role_id"], 0),
             me["role_id"], me["name"], me["gender"]),
        )
        if cur.rowcount == 0:
            raise err(409, "คุณโหวตเรื่องนี้ไปแล้ว แก้ไม่ได้")
        finish_if_complete(cur, row["poll_id"])
    return {"ok": True}


@app.get("/api/options/{oid}/photo")
def photo(oid: int):
    with pool.connection() as c, c.cursor() as cur:
        cur.execute("SELECT photo, photo_mime FROM options WHERE id = %s", (oid,))
        row = cur.fetchone()
    if not row or row["photo"] is None:
        raise err(404, "ไม่มีรูป")
    return Response(bytes(row["photo"]), media_type=row["photo_mime"],
                    headers={"Cache-Control": "public, max-age=31536000, immutable"})


# ---------- คิดเงิน (bill) ----------
# One bill per trip. Amounts are satang (int). Flow: add expenses -> everyone presses "ยืนยัน"
# -> suggested transfers appear -> the receiver (or admin) presses "ได้รับแล้ว". See docs/spec/bill.md.

MAX_AMOUNT = 10_000_000_00  # 10M baht


def bill_actor(cur, token: str | None, admin_key: str) -> tuple[dict | None, bool]:
    """(player or None, is_admin). Needs one of the two."""
    me = find_me(cur, token)
    adm = is_admin(admin_key)
    if not me and not adm:
        raise err(401, "ยังไม่ได้เข้าห้อง")
    return me, adm


def bill_has_payments(cur) -> bool:
    cur.execute("SELECT EXISTS (SELECT 1 FROM bill_payments) AS x")
    return cur.fetchone()["x"]


def bill_changed(cur) -> None:
    """Expenses changed: every confirmation is void. Refused once a transfer is marked paid."""
    if bill_has_payments(cur):
        raise err(409, "มีคนกดได้รับเงินแล้ว แก้บิลไม่ได้ ให้ยกเลิก \"ได้รับแล้ว\" ก่อน")
    cur.execute("DELETE FROM bill_confirms")


def settle(net: dict[str, int]) -> list[dict]:
    """Greedy: biggest debtor pays biggest creditor. At most n-1 transfers, deterministic for the same input."""
    debt = sorted(([-v, k] for k, v in net.items() if v < 0), key=lambda x: (-x[0], x[1]))
    cred = sorted(([v, k] for k, v in net.items() if v > 0), key=lambda x: (-x[0], x[1]))
    out, i, j = [], 0, 0
    while i < len(debt) and j < len(cred):
        amt = min(debt[i][0], cred[j][0])
        out.append({"from": debt[i][1], "to": cred[j][1], "amount": amt})
        debt[i][0] -= amt
        cred[j][0] -= amt
        if not debt[i][0]:
            i += 1
        if not cred[j][0]:
            j += 1
    return out


@app.get("/api/bill")
def get_bill(tv_token: str | None = Cookie(None), x_admin_key: str = Header("")):
    with pool.connection() as c, c.cursor() as cur:
        me, adm = bill_actor(cur, tv_token, x_admin_key)
        cur.execute("SELECT id, name FROM players ORDER BY name")
        players = cur.fetchall()
        cur.execute("SELECT * FROM expenses ORDER BY created_at DESC, id DESC")
        exps = cur.fetchall()
        cur.execute("SELECT * FROM expense_shares")
        shares: dict[int, dict[str, int]] = {}
        for s in cur.fetchall():
            shares.setdefault(s["expense_id"], {})[str(s["player_id"])] = s["share"]
        cur.execute("SELECT player_id FROM bill_confirms")
        confirmed = {str(r["player_id"]) for r in cur.fetchall()}
        cur.execute("SELECT * FROM bill_payments")
        paid = {(str(r["from_id"]), str(r["to_id"])): r for r in cur.fetchall()}

    paid_sum = {str(p["id"]): 0 for p in players}
    owe_sum = dict(paid_sum)
    for e in exps:
        paid_sum[str(e["payer_id"])] = paid_sum.get(str(e["payer_id"]), 0) + e["amount"]
        for pid, s in shares.get(e["id"], {}).items():
            owe_sum[pid] = owe_sum.get(pid, 0) + s
    net = {k: paid_sum[k] - owe_sum.get(k, 0) for k in paid_sum}
    # only people in the bill have to confirm
    involved = {k for k in net if paid_sum[k] or owe_sum.get(k)}
    all_ok = bool(exps) and involved <= confirmed
    transfers = settle(net) if all_ok else []
    for t in transfers:
        p = paid.get((t["from"], t["to"]))
        t["paid"] = bool(p and p["amount"] == t["amount"])
    return {
        "me": me and str(me["id"]),
        "admin": adm,
        "players": [{"id": str(p["id"]), "name": p["name"]} for p in players],
        "expenses": [
            {"id": e["id"], "title": e["title"], "amount": e["amount"], "payer": str(e["payer_id"]),
             "mode": e["split_mode"], "note": e["note"], "shares": shares.get(e["id"], {}),
             "mine": bool(me and e["created_by"] == me["id"]), "at": e["created_at"].isoformat(),
             "receipt": f"/api/expenses/{e['id']}/receipt?v={e['receipt_key'][-12:]}" if e["receipt_key"] else None}
            for e in exps
        ],
        "summary": [
            {"id": k, "paid": paid_sum[k], "owe": owe_sum.get(k, 0), "net": net[k],
             "involved": k in involved, "confirmed": k in confirmed}
            for k in paid_sum
        ],
        "total": sum(e["amount"] for e in exps),
        "all_confirmed": all_ok,
        "locked": bool(paid),
        "uploads": storage.enabled(),
        "transfers": transfers,
    }


class ExpenseIn(BaseModel):
    title: str = Field(min_length=1, max_length=60)
    amount: int = Field(gt=0, le=MAX_AMOUNT)          # satang
    payer_id: uuid.UUID
    mode: str = Field(pattern="^(equal|custom)$")
    shares: dict[uuid.UUID, int]                      # equal: {player: anything}; custom: {player: satang}
    note: str = Field("", max_length=200)


def split_shares(cur, body: ExpenseIn) -> dict[uuid.UUID, int]:
    ids = list(body.shares)
    cur.execute("SELECT id FROM players WHERE id = ANY(%s) ORDER BY name", (ids + [body.payer_id],))
    known = [r["id"] for r in cur.fetchall()]
    if body.payer_id not in known or any(i not in known for i in ids):
        raise err(400, "มีชื่อที่ไม่อยู่ในห้องแล้ว รีเฟรชแล้วลองใหม่")
    if body.mode == "equal":
        who = [i for i in known if i in body.shares]  # sorted by name: the extra satang go to the first ones
        if not who:
            raise err(400, "เลือกคนหารอย่างน้อย 1 คน")
        q, r = divmod(body.amount, len(who))
        return {p: q + (1 if n < r else 0) for n, p in enumerate(who)}
    out = {p: s for p, s in body.shares.items() if s}
    if any(s < 0 for s in out.values()) or not out:
        raise err(400, "ใส่ยอดของแต่ละคนให้ถูก")
    if sum(out.values()) != body.amount:
        raise err(400, "ยอดรายคนรวมกันไม่เท่ากับยอดรวม")
    return out


def save_expense(cur, eid: int, body: ExpenseIn) -> None:
    sh = split_shares(cur, body)
    cur.execute("DELETE FROM expense_shares WHERE expense_id = %s", (eid,))
    for p, s in sh.items():
        cur.execute("INSERT INTO expense_shares (expense_id, player_id, share) VALUES (%s, %s, %s)", (eid, p, s))


def own_expense(cur, eid: int, me: dict | None, adm: bool) -> None:
    cur.execute("SELECT created_by FROM expenses WHERE id = %s", (eid,))
    row = cur.fetchone()
    if not row:
        raise err(404, "ไม่มีรายการนี้")
    if not adm and not (me and row["created_by"] == me["id"]):
        raise err(403, "แก้หรือลบได้เฉพาะคนที่เพิ่มรายการนี้ หรือแอดมิน")


@app.post("/api/expenses")
def add_expense(body: ExpenseIn, tv_token: str | None = Cookie(None), x_admin_key: str = Header("")):
    with pool.connection() as c, c.cursor() as cur:
        lock(cur)
        me, _ = bill_actor(cur, tv_token, x_admin_key)
        bill_changed(cur)
        cur.execute(
            """INSERT INTO expenses (title, amount, payer_id, split_mode, note, created_by)
               VALUES (%s, %s, %s, %s, %s, %s) RETURNING id""",
            (body.title.strip(), body.amount, body.payer_id, body.mode, body.note.strip(), me and me["id"]),
        )
        eid = cur.fetchone()["id"]
        save_expense(cur, eid, body)
    return {"ok": True, "id": eid}


@app.put("/api/expenses/{eid}")
def edit_expense(eid: int, body: ExpenseIn, tv_token: str | None = Cookie(None), x_admin_key: str = Header("")):
    with pool.connection() as c, c.cursor() as cur:
        lock(cur)
        me, adm = bill_actor(cur, tv_token, x_admin_key)
        own_expense(cur, eid, me, adm)
        bill_changed(cur)
        cur.execute(
            "UPDATE expenses SET title = %s, amount = %s, payer_id = %s, split_mode = %s, note = %s WHERE id = %s",
            (body.title.strip(), body.amount, body.payer_id, body.mode, body.note.strip(), eid),
        )
        save_expense(cur, eid, body)
    return {"ok": True}


@app.delete("/api/expenses/{eid}")
def delete_expense(eid: int, tv_token: str | None = Cookie(None), x_admin_key: str = Header("")):
    with pool.connection() as c, c.cursor() as cur:
        lock(cur)
        me, adm = bill_actor(cur, tv_token, x_admin_key)
        own_expense(cur, eid, me, adm)
        bill_changed(cur)
        cur.execute("DELETE FROM expenses WHERE id = %s RETURNING receipt_key", (eid,))
        old = cur.fetchone()["receipt_key"]
    storage.delete([old])  # after commit
    return {"ok": True}


def receipt_key(cur, eid: int, mime: str) -> str:
    """receipts/trip=<n>/dt=<expense date>/expense=<id>/<upload time>-<rand>.<ext>  (dates in Asia/Bangkok)"""
    cur.execute(
        """SELECT r.trip_id,
                  to_char(e.created_at AT TIME ZONE 'Asia/Bangkok', 'YYYY-MM-DD') AS dt,
                  to_char(now() AT TIME ZONE 'Asia/Bangkok', 'YYYYMMDD-HH24MISS') AS ts
           FROM expenses e CROSS JOIN room r WHERE e.id = %s""",
        (eid,),
    )
    r = cur.fetchone()
    return (f"receipts/trip={r['trip_id']}/dt={r['dt']}/expense={eid}/"
            f"{r['ts']}-{secrets.token_hex(3)}.{mime.split('/')[1]}")


def receipt_store(cur, eid: int, key: str | None, mime: str | None) -> str | None:
    """Point the expense at a new receipt (or none); returns the old key to delete after commit."""
    cur.execute("SELECT receipt_key FROM expenses WHERE id = %s FOR UPDATE", (eid,))
    old = cur.fetchone()["receipt_key"]
    cur.execute("UPDATE expenses SET receipt_key = %s, receipt_mime = %s WHERE id = %s", (key, mime, eid))
    return old


@app.put("/api/expenses/{eid}/receipt")
async def upload_receipt(eid: int, request: Request, tv_token: str | None = Cookie(None),
                         x_admin_key: str = Header("")):
    """Raw image body, shrunk by the browser. Doesn't touch the amounts, so it works on a locked bill too."""
    if not storage.enabled():
        raise err(503, "ยังไม่ได้ตั้งค่าที่เก็บไฟล์ (S3)")
    mime = request.headers.get("content-type", "").split(";")[0]
    if mime not in PHOTO_TYPES:
        raise err(415, "รองรับเฉพาะ JPEG, PNG, WebP")
    data = await request.body()
    if not data or len(data) > MAX_PHOTO:
        raise err(413, "รูปใหญ่เกิน 3 MB")
    with pool.connection() as c, c.cursor() as cur:
        me, adm = bill_actor(cur, tv_token, x_admin_key)
        own_expense(cur, eid, me, adm)
        key = receipt_key(cur, eid, mime)
    storage.put(key, data, mime)
    with pool.connection() as c, c.cursor() as cur:
        cur.execute("SELECT 1 FROM expenses WHERE id = %s", (eid,))
        if not cur.fetchone():  # deleted while uploading
            storage.delete([key])
            raise err(404, "ไม่มีรายการนี้")
        old = receipt_store(cur, eid, key, mime)
    storage.delete([old])
    return {"ok": True}


@app.delete("/api/expenses/{eid}/receipt")
def delete_receipt(eid: int, tv_token: str | None = Cookie(None), x_admin_key: str = Header("")):
    with pool.connection() as c, c.cursor() as cur:
        me, adm = bill_actor(cur, tv_token, x_admin_key)
        own_expense(cur, eid, me, adm)
        old = receipt_store(cur, eid, None, None)
    storage.delete([old])
    return {"ok": True}


@app.get("/api/expenses/{eid}/receipt")
def get_receipt(eid: int, tv_token: str | None = Cookie(None), x_admin_key: str = Header("")):
    with pool.connection() as c, c.cursor() as cur:
        bill_actor(cur, tv_token, x_admin_key)  # players in the room only
        cur.execute("SELECT receipt_key, receipt_mime FROM expenses WHERE id = %s", (eid,))
        row = cur.fetchone()
    if not row or not row["receipt_key"] or not storage.enabled():
        raise err(404, "ไม่มีรูป")
    return Response(storage.get(row["receipt_key"]), media_type=row["receipt_mime"],
                    headers={"Cache-Control": "private, max-age=31536000, immutable"})


class OnIn(BaseModel):
    on: bool


@app.post("/api/bill/confirm")
def confirm_bill(body: OnIn, tv_token: str | None = Cookie(None)):
    with pool.connection() as c, c.cursor() as cur:
        lock(cur)
        me = find_me(cur, tv_token)
        if not me:
            raise err(401, "ยังไม่ได้เข้าห้อง")
        if body.on:
            cur.execute("INSERT INTO bill_confirms (player_id) VALUES (%s) ON CONFLICT DO NOTHING", (me["id"],))
        else:
            if bill_has_payments(cur):
                raise err(409, "มีคนกดได้รับเงินแล้ว ยกเลิกยืนยันไม่ได้")
            cur.execute("DELETE FROM bill_confirms WHERE player_id = %s", (me["id"],))
    return {"ok": True}


class PayIn(BaseModel):
    from_id: uuid.UUID
    to_id: uuid.UUID
    amount: int
    on: bool


@app.post("/api/bill/paid")
def mark_paid(body: PayIn, tv_token: str | None = Cookie(None), x_admin_key: str = Header("")):
    """The receiver (or admin) marks one suggested transfer as received / not received."""
    with pool.connection() as c, c.cursor() as cur:
        lock(cur)
        me, adm = bill_actor(cur, tv_token, x_admin_key)
        if not adm and me["id"] != body.to_id:
            raise err(403, "กดได้เฉพาะคนรับเงิน")
        if body.on:
            cur.execute(
                """INSERT INTO bill_payments (from_id, to_id, amount, paid_by) VALUES (%s, %s, %s, %s)
                   ON CONFLICT (from_id, to_id) DO UPDATE SET amount = EXCLUDED.amount, paid_by = EXCLUDED.paid_by,
                   paid_at = now()""",
                (body.from_id, body.to_id, body.amount, me and me["id"]),
            )
        else:
            cur.execute("DELETE FROM bill_payments WHERE from_id = %s AND to_id = %s", (body.from_id, body.to_id))
    return {"ok": True}


def bill_in_use(cur, pid: uuid.UUID | None = None) -> bool:
    if pid is None:
        cur.execute("SELECT EXISTS (SELECT 1 FROM expenses) AS x")
    else:
        cur.execute(
            """SELECT EXISTS (SELECT 1 FROM expenses WHERE payer_id = %(p)s)
                   OR EXISTS (SELECT 1 FROM expense_shares WHERE player_id = %(p)s) AS x""",
            {"p": pid},
        )
    return cur.fetchone()["x"]


# ---------- admin: room & roles ----------

admin = Depends(require_admin)


@app.get("/api/admin/check", dependencies=[admin])
def admin_check():
    return {"ok": True}


class RoomIn(BaseModel):
    score_range: int | None = Field(None, ge=1, le=20)
    score_mode: str | None = Field(None, pattern="^(random|fixed)$")


@app.put("/api/admin/room", dependencies=[admin])
def set_room(body: RoomIn):
    with pool.connection() as c, c.cursor() as cur:
        lock(cur)
        if body.score_mode is not None:
            # one set of weights per vote: never switch while a poll is open
            if (active_poll(cur) or {}).get("status") == "open":
                raise err(409, "มีเรื่องเปิดโหวตอยู่ ปิดโหวตก่อนแล้วค่อยเปลี่ยนวิธีให้คะแนน")
            cur.execute("UPDATE room SET score_mode = %s WHERE id = 1", (body.score_mode,))
        if body.score_range is not None:
            cur.execute("UPDATE room SET score_range = %s WHERE id = 1", (body.score_range,))
            # Re-draw today's scores with the new range, unless a poll is open: then the range waits
            # for the next draw so the open vote keeps one set of weights.
            if (active_poll(cur) or {}).get("status") != "open":
                cur.execute(f"DELETE FROM daily_scores WHERE day = {TODAY}")
                return {"ok": True, "redrawn": True}
    return {"ok": True, "redrawn": False}


class RoleIn(BaseModel):
    name_m: str | None = Field(None, min_length=1, max_length=60)
    name_f: str | None = Field(None, min_length=1, max_length=60)
    count: int | None = Field(None, ge=0, le=20)
    enabled: bool | None = None
    fixed_score: int | None = Field(None, ge=-20, le=20)


@app.patch("/api/admin/roles/{rid}", dependencies=[admin])
def patch_role(rid: str, body: RoleIn):
    fields = body.model_dump(exclude_none=True)
    if not fields:
        return {"ok": True}
    with pool.connection() as c, c.cursor() as cur:
        lock(cur)
        if fields.get("enabled") is False and rid in held_roles(cur):
            raise err(409, "มีคนได้อาชีพนี้แล้ว ปิดไม่ได้ ต้องรีเซ็ตบทบาทก่อน")
        if "count" in fields and fields["count"] < holders(cur).get(rid, 0):
            raise err(409, f"มีคนได้อาชีพนี้แล้ว {holders(cur)[rid]} คน ลดจำนวนช่องให้น้อยกว่านั้นไม่ได้")
        if "fixed_score" in fields and (active_poll(cur) or {}).get("status") == "open":
            raise err(409, "มีเรื่องเปิดโหวตอยู่ ปิดโหวตก่อนแล้วค่อยแก้คะแนน")
        sets = ", ".join(f"{k} = %({k})s" for k in fields)  # keys come from the pydantic model, not the client
        cur.execute(f"UPDATE roles SET {sets} WHERE id = %(rid)s", {**fields, "rid": rid})
        if cur.rowcount == 0:
            raise err(404, "ไม่มีอาชีพนี้")
    return {"ok": True}


class PresetIn(BaseModel):
    preset: str = Field(pattern="^(p5|p10|all)$")


def apply_preset(cur, name: str) -> int:
    """Enable the preset's roles (1 slot each; "all" = every role at its roles.json count).
    A role someone already holds is never switched off. Returns how many were kept on that way."""
    counts = {r["id"]: r["count"] for r in json.loads((ROOT / "app" / "data" / "roles.json").read_text())["roles"]}
    held = holders(cur)
    cur.execute("SELECT id FROM roles")
    skipped = 0
    for (rid,) in ((r["id"],) for r in cur.fetchall()):
        want = name == "all" or rid in PRESETS[name]
        if not want and rid in held:
            skipped += 1
            continue
        count = max(counts.get(rid, 1) if name == "all" else 1, held.get(rid, 0))  # never below its holders
        cur.execute("UPDATE roles SET enabled = %s, count = CASE WHEN %s THEN %s ELSE count END WHERE id = %s",
                    (want, want, count, rid))
    return skipped


@app.post("/api/admin/roles/preset", dependencies=[admin])
def preset(body: PresetIn):
    with pool.connection() as c, c.cursor() as cur:
        lock(cur)
        return {"ok": True, "skipped": apply_preset(cur, body.preset)}


@app.post("/api/admin/roles/reset", dependencies=[admin])
def reset_roles():
    """Everyone loses their role and must join again. Past poll results keep their snapshot."""
    with pool.connection() as c, c.cursor() as cur:
        lock(cur)
        poll = active_poll(cur)
        if poll and poll["status"] == "open":
            raise err(409, "มีเรื่องที่กำลังโหวตอยู่ ปิดโหวตก่อนแล้วค่อยรีเซ็ตบทบาท")
        if bill_in_use(cur):
            raise err(409, "ยังมีบิลค้างอยู่ ล้างบิลก่อนแล้วค่อยรีเซ็ตบทบาท")
        cur.execute("DELETE FROM players")
    return {"ok": True}


@app.post("/api/admin/polls/reset", dependencies=[admin])
def reset_polls():
    """End of trip: delete every poll (draft, open, closed) with its options, photos and votes.
    Players and roles stay; use roles/reset for those."""
    with pool.connection() as c, c.cursor() as cur:
        lock(cur)
        cur.execute("DELETE FROM polls")
        n = cur.rowcount
    return {"ok": True, "deleted": n}


@app.delete("/api/admin/players/{pid}", dependencies=[admin])
def kick(pid: uuid.UUID):
    """Remove one player (e.g. typo in name). Their slot goes back in the pool."""
    with pool.connection() as c, c.cursor() as cur:
        lock(cur)
        if bill_in_use(cur, pid):
            raise err(409, "คนนี้มีรายการในบิล ลบรายการหรือล้างบิลก่อน")
        cur.execute("DELETE FROM bill_payments WHERE from_id = %(p)s OR to_id = %(p)s", {"p": pid})
        poll = active_poll(cur)
        if poll and poll["status"] == "open":
            cur.execute("DELETE FROM votes WHERE poll_id = %s AND player_id = %s", (poll["id"], pid))
        cur.execute("DELETE FROM players WHERE id = %s", (pid,))
        if poll and poll["status"] == "open":
            finish_if_complete(cur, poll["id"])  # the one we were waiting for may have been removed
    return {"ok": True}


@app.post("/api/admin/bill/reset", dependencies=[admin])
def reset_bill():
    """End of trip: wipe every expense, confirmation and payment mark, and start trip number +1. Players stay."""
    with pool.connection() as c, c.cursor() as cur:
        lock(cur)
        cur.execute("DELETE FROM bill_payments")
        cur.execute("DELETE FROM bill_confirms")
        cur.execute("DELETE FROM expenses RETURNING receipt_key")
        keys = [r["receipt_key"] for r in cur.fetchall()]
        cur.execute("UPDATE room SET trip_id = trip_id + 1")  # next trip's receipts go to a new trip= folder
    storage.delete(keys)
    return {"ok": True, "deleted": len(keys)}


# ---------- admin: polls ----------

class TitleIn(BaseModel):
    title: str = Field(min_length=1, max_length=80)


@app.post("/api/admin/polls", dependencies=[admin])
def create_poll(body: TitleIn):
    with pool.connection() as c, c.cursor() as cur:
        lock(cur)
        if active_poll(cur):
            raise err(409, "ยังมีเรื่องที่ไม่ได้ปิดอยู่ เปิดได้ทีละเรื่อง")
        cur.execute("INSERT INTO polls (title) VALUES (%s) RETURNING id", (body.title.strip(),))
        pid = cur.fetchone()["id"]
    return {"ok": True, "id": pid}


@app.patch("/api/admin/polls/{pid}", dependencies=[admin])
def rename_poll(pid: int, body: TitleIn):
    with pool.connection() as c:
        if c.execute("UPDATE polls SET title = %s WHERE id = %s", (body.title.strip(), pid)).rowcount == 0:
            raise err(404, "ไม่มีเรื่องนี้")
    return {"ok": True}


@app.delete("/api/admin/polls/{pid}", dependencies=[admin])
def delete_poll(pid: int):
    with pool.connection() as c, c.cursor() as cur:
        lock(cur)
        if get_poll(cur, pid)["status"] != "draft":
            raise err(409, "ลบได้เฉพาะเรื่องที่ยังไม่เปิดโหวต")
        cur.execute("DELETE FROM polls WHERE id = %s", (pid,))
    return {"ok": True}


@app.post("/api/admin/polls/{pid}/open", dependencies=[admin])
def open_poll(pid: int):
    with pool.connection() as c, c.cursor() as cur:
        lock(cur)
        if get_poll(cur, pid)["status"] != "draft":
            raise err(409, "เรื่องนี้เปิดไปแล้ว")
        cur.execute("SELECT count(*) AS n FROM options WHERE poll_id = %s", (pid,))
        n = cur.fetchone()["n"]
        if not MIN_OPTIONS <= n <= MAX_OPTIONS:
            raise err(409, f"ต้องมีตัวเลือก {MIN_OPTIONS} ถึง {MAX_OPTIONS} ตัวก่อนเปิดโหวต")
        cur.execute("UPDATE polls SET status = 'open' WHERE id = %s", (pid,))
    return {"ok": True}


@app.post("/api/admin/polls/{pid}/close", dependencies=[admin])
def close_poll(pid: int):
    """Close voting now, before everyone has voted, and show the result of the votes so far."""
    with pool.connection() as c, c.cursor() as cur:
        lock(cur)
        if get_poll(cur, pid)["status"] != "open":
            raise err(409, "เรื่องนี้ไม่ได้เปิดโหวตอยู่")
        if not vote_count(cur, pid):
            raise err(409, "ยังไม่มีใครโหวต ถ้าไม่ใช้เรื่องนี้แล้ว ให้ปล่อยไว้หรือรอโหวต")
        finish_poll(cur, pid)
    return {"ok": True}


# ---------- admin: options ----------

class OptionIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)


@app.post("/api/admin/polls/{pid}/options", dependencies=[admin])
def add_option(pid: int, body: OptionIn):
    with pool.connection() as c, c.cursor() as cur:
        lock(cur)
        options_editable(cur, get_poll(cur, pid))
        cur.execute("SELECT count(*) AS n, coalesce(max(pos), -1) AS mx FROM options WHERE poll_id = %s", (pid,))
        row = cur.fetchone()
        if row["n"] >= MAX_OPTIONS:
            raise err(409, f"ตัวเลือกได้สูงสุด {MAX_OPTIONS} ตัว")
        cur.execute("INSERT INTO options (poll_id, pos, name) VALUES (%s,%s,%s)", (pid, row["mx"] + 1, body.name.strip()))
    return {"ok": True}


@app.patch("/api/admin/options/{oid}", dependencies=[admin])
def rename_option(oid: int, body: OptionIn):
    with pool.connection() as c:
        if c.execute("UPDATE options SET name = %s WHERE id = %s", (body.name.strip(), oid)).rowcount == 0:
            raise err(404, "ไม่มีตัวเลือกนี้")
    return {"ok": True}


@app.delete("/api/admin/options/{oid}", dependencies=[admin])
def delete_option(oid: int):
    with pool.connection() as c, c.cursor() as cur:
        lock(cur)
        cur.execute("SELECT poll_id FROM options WHERE id = %s", (oid,))
        row = cur.fetchone()
        if not row:
            raise err(404, "ไม่มีตัวเลือกนี้")
        poll = get_poll(cur, row["poll_id"])
        options_editable(cur, poll)
        if poll["status"] == "open":
            cur.execute("SELECT count(*) AS n FROM options WHERE poll_id = %s", (poll["id"],))
            if cur.fetchone()["n"] <= MIN_OPTIONS:
                raise err(409, f"เปิดโหวตอยู่ ต้องมีอย่างน้อย {MIN_OPTIONS} ตัวเลือก")
        cur.execute("DELETE FROM options WHERE id = %s", (oid,))
    return {"ok": True}


@app.put("/api/admin/options/{oid}/photo", dependencies=[admin])
async def upload_photo(oid: int, request: Request):
    """Raw image body. The browser already shrinks it to ≤800px JPEG before sending."""
    mime = request.headers.get("content-type", "").split(";")[0]
    if mime not in PHOTO_TYPES:
        raise err(415, "รองรับเฉพาะ JPEG, PNG, WebP")
    data = await request.body()
    if not data or len(data) > MAX_PHOTO:
        raise err(413, "รูปใหญ่เกิน 3 MB")
    with pool.connection() as c:
        n = c.execute(
            "UPDATE options SET photo = %s, photo_mime = %s, photo_rev = photo_rev + 1 WHERE id = %s",
            (data, mime, oid),
        ).rowcount
    if n == 0:
        raise err(404, "ไม่มีตัวเลือกนี้")
    return {"ok": True}


# ---------- static ----------

app.mount("/static", StaticFiles(directory=ROOT / "app" / "static"), name="static")
app.mount("/images", StaticFiles(directory=ROOT / "app" / "static" / "images"), name="images")


@app.get("/")
def index():
    return FileResponse(ROOT / "app" / "static" / "index.html")
