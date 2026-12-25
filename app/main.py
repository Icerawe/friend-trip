"""ทริปป่วน (Friend Trip): FastAPI + Postgres backend.

Behaviour reference: docs/ui/v0-draft.html (draft) + CHANGELOG.md, with docs/spec/workflow.md on top:
- players draw a role once; it carries across polls until the admin resets roles
- the admin runs one poll ("เรื่อง") at a time: draft -> open -> closed
- a poll closes and shows its result by itself once every player has voted
- role scores are re-drawn every day (Asia/Bangkok) in -N..+N; a vote keeps the score of the day it was cast

Multi-trip (docs/spec/multi-trip.md): anyone signed in with LINE (LIFF) can create a trip and becomes its owner
(and always a player of it).
Friends open /t/{code}. Every trip endpoint lives under /api/t/{code} and goes through open_trip(), which
resolves the trip, the signed-in user, their player in this trip and whether they are an admin of it.
Every query below filters on that trip's id; composite FKs in schema.sql stop cross-trip rows as a second line.

Visibility rule (CHANGELOG 1.2): other players' roles and votes never leave the
server before they are revealed, so the state endpoint only sends what the caller may see.
"""

import hashlib
import io
import json
import os
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

import psycopg
from dotenv import load_dotenv
from fastapi import (
    APIRouter,
    Cookie,
    Depends,
    FastAPI,
    HTTPException,
    Request,
    Response,
)
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, Field
import segno

from app import storage

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")  # local dev; on Render the env vars are already set (not overridden)

SESSION_COOKIE = "ft_session"
SESSION_DAYS = 90
LINE_CHANNEL_ID = os.environ.get("LINE_CHANNEL_ID", "")
LIFF_ID = os.environ.get("LIFF_ID", "")
# Local dev / tests only: sign in by name without LINE. Never set this on Render.
DEV_LOGIN = os.environ.get("DEV_LOGIN") == "1"
# "สรุปทริป" donation prompt in the bill tab. The developer's PromptPay number; empty turns the prompt off.
def _promptpay_phone(raw: str) -> str:
    """A Thai mobile number as 0XXXXXXXXX (accepts dashes, spaces, +66 / 66). Anything else turns the card off."""
    n = "".join(ch for ch in raw if ch.isdigit())
    if n.startswith("66") and len(n) == 11:
        n = "0" + n[2:]
    if raw.strip() and not (len(n) == 10 and n.startswith("0")):
        print("PROMPTPAY_ID is not a Thai mobile number (0XXXXXXXXX): donation card off")
        return ""
    return n


PROMPTPAY_ID = _promptpay_phone(os.environ.get("PROMPTPAY_ID", ""))
DONATE_PER_HEAD = 10_00  # satang
DONATE_MIN_USE = 3       # asked only once the trip has at least this many opened polls or expenses

# Role presets by trip size: enabled roles, one slot each. "all" = every role at its roles.json count.
PRESET5 = ["guide", "loan", "rider", "photo", "foodie"]
PRESETS = {"p5": PRESET5, "p10": PRESET5 + ["doctor", "house", "dj", "diplomat", "beggar"]}
# a new trip for n people opens the first n of these, one slot each (15 = every role; the touchiest names last)
SIZE_ORDER = PRESETS["p10"] + ["wiki", "guard", "coder", "follower", "local"]
MAX_PHOTO = 3 * 1024 * 1024
PHOTO_TYPES = {"image/jpeg", "image/png", "image/webp"}
MIN_OPTIONS, MAX_OPTIONS = 2, 6
HISTORY_LIMIT = 20
# Usage limits per tier (users.tier). A trip's player cap follows its owner's tier. docs/spec/multi-trip.md
TIERS = {
    "default": {"trips": 3, "players": 15},  # trips a user may own at once / players per trip
}


def limits(tier: str | None) -> dict:
    return TIERS.get(tier or "default", TIERS["default"])
CODE_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"  # no 0/o, 1/l/i: easy to read out loud
CODE_LEN = 8


def conninfo() -> str:
    return make_conninfo(
        host=os.environ["DB_HOST"],
        port=os.environ.get("DB_PORT", "5432"),
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"],
        dbname=os.environ.get("DB_NAME", "postgres"),
        sslmode=os.environ.get("DB_SSLMODE", "require"),
    )


SCHEMA = os.environ["DB_SCHEMA"]  # friendtrip_prod / friendtrip_uat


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


def roles_json() -> list[dict]:
    return json.loads((ROOT / "app" / "data" / "roles.json").read_text())["roles"]


def sync_roles(cur, tid: int | None = None) -> None:
    """Add roles.json roles a trip doesn't have yet, and keep display order in step with roles.json.
    Admin edits (count, on/off, fixed score) are kept. tid=None: every trip."""
    for i, r in enumerate(roles_json()):
        cur.execute(
            """INSERT INTO roles (trip_id, id, name_m, name_f, count, enabled, duty, sort, fixed_score)
               SELECT t.id, %s, %s, %s, %s, %s, %s, %s, %s FROM trips t WHERE %s::int IS NULL OR t.id = %s
               ON CONFLICT (trip_id, id) DO UPDATE SET sort = EXCLUDED.sort,
                   fixed_score = COALESCE(roles.fixed_score, EXCLUDED.fixed_score)""",
            (r["id"], r["name_m"], r["name_f"], r["count"], r.get("on", True), r["duty"], i, r.get("score", 0),
             tid, tid),
        )


def migrate() -> None:
    with pool.connection() as c:
        c.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(SCHEMA)))
        _configure(c)
        legacy = c.execute(
            """SELECT EXISTS (SELECT 1 FROM information_schema.tables
                              WHERE table_schema = %s AND table_name = 'room') AS x""", (SCHEMA,)
        ).fetchone()["x"]
        if legacy:  # the old single-room schema (friendtrip): never run on it, its data stays as it is
            raise RuntimeError(f"DB_SCHEMA={SCHEMA} holds the old single-room tables; point DB_SCHEMA at a new schema")
        c.execute((ROOT / "app" / "schema.sql").read_text())
        with c.cursor() as cur:
            sync_roles(cur)
            # Polls that were complete before auto-close existed.
            cur.execute("UPDATE polls SET status = 'closed' WHERE status = 'reveal'")
            cur.execute("SELECT id, trip_id FROM polls WHERE status = 'open'")
            for p in cur.fetchall():
                finish_if_complete(cur, p["trip_id"], p["id"])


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


def hash_token(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def session_user(cur, token: str | None) -> dict | None:
    if not token:
        return None
    cur.execute(
        """SELECT u.* FROM sessions s JOIN users u ON u.id = s.user_id
           WHERE s.token_hash = %s AND s.expires_at > now()""",
        (hash_token(token),),
    )
    return cur.fetchone()


def need_user(cur, token: str | None) -> dict:
    """401 means exactly this (no / expired session): the page signs in again. Other refusals use 403."""
    user = session_user(cur, token)
    if not user:
        raise err(401, "ต้องเข้าสู่ระบบด้วย LINE ก่อน")
    return user


@dataclass
class Ctx:
    trip: dict
    user: dict
    me: dict | None  # this user's player in this trip
    admin: bool
    owner: bool

    @property
    def tid(self) -> int:
        return self.trip["id"]


class TripReq:
    """Path code + session cookie of a /api/t/{code} request. Resolved inside the endpoint's transaction."""

    def __init__(self, code: str, ft_session: str | None = Cookie(None)):
        self.code = code
        self.session = ft_session


def open_trip(cur, r: TripReq, lock: bool = False) -> Ctx:
    """Resolve the trip and the caller. lock=True takes the trip row lock: joins, role edits,
    poll transitions and bill changes inside one trip run one at a time (other trips are not blocked)."""
    user = need_user(cur, r.session)
    cur.execute(
        f"SELECT * FROM trips WHERE code = %s AND archived_at IS NULL{' FOR UPDATE' if lock else ''}",
        (r.code,),
    )
    trip = cur.fetchone()
    if not trip:
        raise err(404, "ไม่มีทริปนี้ ลองเช็กลิงก์อีกที")
    cur.execute("SELECT * FROM players WHERE trip_id = %s AND user_id = %s", (trip["id"], user["id"]))
    me = cur.fetchone()
    cur.execute("SELECT role FROM trip_admins WHERE trip_id = %s AND user_id = %s", (trip["id"], user["id"]))
    adm = cur.fetchone()
    return Ctx(trip, user, me, bool(adm), bool(adm and adm["role"] == "owner"))


def need_player(ctx: Ctx) -> dict:
    if not ctx.me:
        raise err(403, "ยังไม่ได้เข้าทริปนี้")
    return ctx.me


def need_admin(ctx: Ctx) -> None:
    if not ctx.admin:
        raise err(403, "เฉพาะแอดมินของทริปนี้")


def free_slots(cur, tid: int) -> list[str]:
    """One entry per undrawn slot of each enabled role (CHANGELOG rule 2)."""
    cur.execute(
        """SELECT r.id, r.count - count(p.id) AS free
           FROM roles r LEFT JOIN players p ON p.trip_id = r.trip_id AND p.role_id = r.id
           WHERE r.trip_id = %s AND r.enabled GROUP BY r.trip_id, r.id ORDER BY r.sort""",
        (tid,),
    )
    return [row["id"] for row in cur.fetchall() for _ in range(max(0, row["free"]))]


TODAY = "(now() AT TIME ZONE 'Asia/Bangkok')::date"


def today_scores(cur, trip: dict) -> tuple[str, dict[str, int]]:
    """Score per role for today: the admin's fixed scores, or (random mode) today's draw."""
    if trip["score_mode"] == "fixed":
        cur.execute(f"SELECT {TODAY} AS day")
        day = cur.fetchone()["day"]
        cur.execute("SELECT id, fixed_score FROM roles WHERE trip_id = %s", (trip["id"],))
        return day.isoformat(), {r["id"]: r["fixed_score"] or 0 for r in cur.fetchall()}
    return drawn_scores(cur, trip)


def drawn_scores(cur, trip: dict) -> tuple[str, dict[str, int]]:
    """Today's random score per role, set on the first request of the day.

    New numbers are drawn only when no poll is open; while one is open, the previous
    day's scores carry over so a vote never changes weight halfway through.
    """
    tid = trip["id"]
    cur.execute(f"SELECT EXISTS (SELECT 1 FROM daily_scores WHERE trip_id = %s AND day = {TODAY}) AS x", (tid,))
    if not cur.fetchone()["x"]:
        cur.execute("SELECT max(day) AS d FROM daily_scores WHERE trip_id = %s", (tid,))
        last = cur.fetchone()["d"]
        cur.execute("SELECT EXISTS (SELECT 1 FROM polls WHERE trip_id = %s AND status = 'open') AS x", (tid,))
        if cur.fetchone()["x"] and last:
            cur.execute(
                f"""INSERT INTO daily_scores (trip_id, day, role_id, score)
                    SELECT trip_id, {TODAY}, role_id, score FROM daily_scores WHERE trip_id = %s AND day = %s
                    ON CONFLICT DO NOTHING""",
                (tid, last),
            )
        # first day ever, a carried-over set missing a role, or nothing open: draw in lo..N, lo = -N + N/2
        cur.execute(
            f"""INSERT INTO daily_scores (trip_id, day, role_id, score)
                SELECT r.trip_id, {TODAY}, r.id,
                       floor(random() * (2 * t.score_range - t.score_range / 2 + 1))::int
                       - t.score_range + t.score_range / 2
                FROM roles r JOIN trips t ON t.id = r.trip_id WHERE r.trip_id = %s
                ON CONFLICT DO NOTHING""",
            (tid,),
        )
    cur.execute(f"SELECT {TODAY} AS day")
    day = cur.fetchone()["day"]
    cur.execute("SELECT role_id, score FROM daily_scores WHERE trip_id = %s AND day = %s", (tid, day))
    return day.isoformat(), {r["role_id"]: r["score"] for r in cur.fetchall()}


def holders(cur, tid: int) -> dict[str, int]:
    """How many players hold each role (roles nobody holds are absent)."""
    cur.execute("SELECT role_id, count(*) AS n FROM players WHERE trip_id = %s GROUP BY role_id", (tid,))
    return {r["role_id"]: r["n"] for r in cur.fetchall()}


def active_poll(cur, tid: int) -> dict | None:
    cur.execute("SELECT * FROM polls WHERE trip_id = %s AND status <> 'closed'", (tid,))
    return cur.fetchone()


def poll_is_open(cur, tid: int) -> bool:
    return (active_poll(cur, tid) or {}).get("status") == "open"


def get_poll(cur, tid: int, pid: int) -> dict:
    cur.execute("SELECT * FROM polls WHERE id = %s AND trip_id = %s", (pid, tid))
    poll = cur.fetchone()
    if not poll:
        raise err(404, "ไม่มีเรื่องนี้")
    return poll


def get_option(cur, tid: int, oid: int) -> dict:
    cur.execute(
        "SELECT o.* FROM options o JOIN polls p ON p.id = o.poll_id WHERE o.id = %s AND p.trip_id = %s",
        (oid, tid),
    )
    row = cur.fetchone()
    if not row:
        raise err(404, "ไม่มีตัวเลือกนี้")
    return row


def vote_count(cur, pid: int) -> int:
    cur.execute("SELECT count(*) AS n FROM votes WHERE poll_id = %s", (pid,))
    return cur.fetchone()["n"]


def options_editable(cur, poll: dict) -> None:
    """Adding/removing choices is allowed until the first vote (CHANGELOG rule 8)."""
    if poll["status"] not in ("draft", "open") or vote_count(cur, poll["id"]):
        raise err(409, "มีคนโหวตแล้ว เพิ่มหรือลบตัวเลือกไม่ได้")


def finish_poll(cur, tid: int, pid: int) -> None:
    """Close an open poll and fix its result: shuffled card order, tie-break seed, unused role slots."""
    cur.execute("SELECT id FROM votes WHERE poll_id = %s", (pid,))
    order = [v["id"] for v in cur.fetchall()]
    secrets.SystemRandom().shuffle(order)
    cur.execute(
        """UPDATE polls SET status = 'closed', reveal_order = %s, tie_seed = %s, leftover = %s
           WHERE id = %s AND trip_id = %s AND status = 'open'""",
        (order, secrets.randbelow(1000), free_slots(cur, tid), pid, tid),
    )


def finish_if_complete(cur, tid: int, pid: int) -> None:
    """Everyone in the trip has voted (and there are at least 2 players) -> close and show the result."""
    cur.execute(
        """SELECT count(*) AS players, count(v.id) AS voted FROM players p
           LEFT JOIN votes v ON v.player_id = p.id AND v.poll_id = %s
           WHERE p.trip_id = %s""",
        (pid, tid),
    )
    row = cur.fetchone()
    if row["players"] >= 2 and row["voted"] == row["players"]:
        finish_poll(cur, tid, pid)


def secure(request: Request) -> bool:
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"


def new_code(cur) -> str:
    while True:
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))
        cur.execute("SELECT 1 FROM trips WHERE code = %s", (code,))
        if not cur.fetchone():
            return code


def trip_limits(cur, tid: int) -> dict:
    """Limits of the trip owner's tier (a trip with no owner yet, e.g. migrated trip 1: default)."""
    cur.execute(
        "SELECT u.tier FROM trip_admins a JOIN users u ON u.id = a.user_id WHERE a.trip_id = %s AND a.role = 'owner'",
        (tid,),
    )
    row = cur.fetchone()
    return limits(row and row["tier"])


MAX_AVOID = 2  # roles a joining player may rule out before the draw (docs/spec/avoid-roles.md)


def add_player(cur, tid: int, user_id, name: str, gender: str, avoid: list[str] | None = None) -> dict:
    """Draw a free role slot, never one of `avoid`. Caller holds the trip lock, so two people can't
    draw the same last slot. `avoid` is used for this draw only and is never stored."""
    name = name.strip()
    if not name:
        raise err(422, "ใส่ชื่อเล่นก่อนนะ")
    cur.execute("SELECT 1 FROM players WHERE trip_id = %s AND name = %s", (tid, name))
    if cur.fetchone():
        raise err(409, "ชื่อนี้มีคนใช้แล้วในทริปนี้ ลองชื่ออื่น")
    cap = trip_limits(cur, tid)["players"]
    cur.execute("SELECT count(*) AS n FROM players WHERE trip_id = %s", (tid,))
    if cur.fetchone()["n"] >= cap:
        raise err(409, f"ทริปนี้เต็มแล้ว ({cap} คน)")
    avoid = avoid or []
    if len(avoid) > MAX_AVOID or len(set(avoid)) != len(avoid):
        raise err(422, f"เลือกบทที่ไม่อยากได้ได้ไม่เกิน {MAX_AVOID} บท")
    if avoid:
        cur.execute("SELECT id FROM roles WHERE trip_id = %s AND enabled AND id = ANY(%s)", (tid, avoid))
        if len(cur.fetchall()) != len(avoid):
            raise err(422, "บทนี้ไม่ได้เปิดใช้ในทริปนี้")
    slots = free_slots(cur, tid)
    if not slots:
        raise err(409, "ไม่มีบทบาทเหลือแล้ว ให้แอดมินเพิ่มช่องก่อน")
    slots = [s for s in slots if s not in avoid]
    if not slots:
        raise err(409, "บทที่ยังว่างอยู่ตรงกับบทที่คุณไม่อยากได้ทั้งหมด ลองเอาออก 1 บท หรือให้แอดมินเพิ่มช่องบทบาท")
    cur.execute(
        "INSERT INTO players (trip_id, user_id, name, gender, role_id) VALUES (%s,%s,%s,%s,%s) RETURNING *",
        (tid, user_id, name, gender, secrets.choice(slots)),
    )
    return cur.fetchone()


# ---------- sign-in (LINE LIFF) ----------

def verify_line_id_token(id_token: str) -> dict:
    """Ask LINE to check the LIFF ID token (signature, expiry, audience = our channel). Returns its claims."""
    if not LINE_CHANNEL_ID:
        raise err(503, "ยังไม่ได้ตั้งค่า LINE_CHANNEL_ID")
    data = urllib.parse.urlencode({"id_token": id_token, "client_id": LINE_CHANNEL_ID}).encode()
    try:
        with urllib.request.urlopen("https://api.line.me/oauth2/v2.1/verify", data=data, timeout=10) as resp:
            claims = json.load(resp)
    except urllib.error.HTTPError:
        raise err(401, "LINE ยืนยันตัวตนไม่ผ่าน ลองเปิดใหม่อีกครั้ง")
    except urllib.error.URLError:
        raise err(502, "ติดต่อ LINE ไม่ได้ ลองใหม่อีกครั้ง")
    if claims.get("aud") != LINE_CHANNEL_ID or not claims.get("sub"):
        raise err(401, "LINE ยืนยันตัวตนไม่ผ่าน")
    return claims


def start_session(cur, request: Request, response: Response, line_sub: str, name: str, picture: str | None) -> dict:
    cur.execute(
        """INSERT INTO users (line_user_id, display_name, picture_url) VALUES (%s, %s, %s)
           ON CONFLICT (line_user_id) DO UPDATE SET display_name = EXCLUDED.display_name,
               picture_url = EXCLUDED.picture_url, last_seen_at = now()
           RETURNING *""",
        (line_sub, name[:60] or "LINE user", picture),
    )
    user = cur.fetchone()
    token = secrets.token_urlsafe(32)
    cur.execute(
        "INSERT INTO sessions (token_hash, user_id, expires_at) VALUES (%s, %s, now() + make_interval(days => %s))",
        (hash_token(token), user["id"], SESSION_DAYS),
    )
    cur.execute("DELETE FROM sessions WHERE user_id = %s AND expires_at < now()", (user["id"],))
    response.set_cookie(
        SESSION_COOKIE, token, max_age=60 * 60 * 24 * SESSION_DAYS, httponly=True, samesite="lax",
        secure=secure(request),
    )
    return user


def user_out(u: dict) -> dict:
    """The signed-in user, for themselves only (lineSub: the page checks it against the browser's LINE account)."""
    return {"id": str(u["id"]), "lineSub": u["line_user_id"], "name": u["display_name"], "picture": u["picture_url"],
            "tier": u["tier"], "limits": limits(u["tier"])}


@app.get("/api/config")
def config():
    return {"liff_id": LIFF_ID, "dev_login": DEV_LOGIN}


class LineIn(BaseModel):
    id_token: str = Field(min_length=10, max_length=4096)


@app.post("/api/auth/line")
def auth_line(body: LineIn, request: Request, response: Response):
    claims = verify_line_id_token(body.id_token)
    with pool.connection() as c, c.cursor() as cur:
        user = start_session(cur, request, response, claims["sub"], claims.get("name", ""), claims.get("picture"))
    return {"ok": True, "user": user_out(user)}


class DevIn(BaseModel):
    name: str = Field(min_length=1, max_length=30)


@app.post("/api/auth/dev")
def auth_dev(body: DevIn, request: Request, response: Response):
    """Local dev / tests only (DEV_LOGIN=1): a fake LINE account per name."""
    if not DEV_LOGIN:
        raise err(404, "Not Found")
    with pool.connection() as c, c.cursor() as cur:
        user = start_session(cur, request, response, f"dev:{body.name}", body.name, None)
    return {"ok": True, "user": user_out(user)}


@app.post("/api/auth/logout")
def logout(response: Response, ft_session: str | None = Cookie(None)):
    if ft_session:
        with pool.connection() as c:
            c.execute("DELETE FROM sessions WHERE token_hash = %s", (hash_token(ft_session),))
    response.delete_cookie(SESSION_COOKIE)
    return {"ok": True}


@app.get("/api/me")
def me(ft_session: str | None = Cookie(None)):
    """The signed-in user and every trip they play in or run."""
    with pool.connection() as c, c.cursor() as cur:
        user = need_user(cur, ft_session)
        cur.execute(
            """SELECT t.code, t.name, t.created_at, a.role AS admin_role, p.name AS player_name
               FROM trips t
               LEFT JOIN trip_admins a ON a.trip_id = t.id AND a.user_id = %(u)s
               LEFT JOIN players p ON p.trip_id = t.id AND p.user_id = %(u)s
               WHERE t.archived_at IS NULL AND (a.user_id IS NOT NULL OR p.id IS NOT NULL)
               ORDER BY t.created_at DESC""",
            {"u": user["id"]},
        )
        trips = cur.fetchall()
    return {
        "user": user_out(user),
        "trips": [{"code": t["code"], "name": t["name"], "admin": t["admin_role"], "player": t["player_name"]}
                  for t in trips],
    }


# ---------- trips ----------

class TripIn(BaseModel):
    """A new trip: its name and how many people are going. The creator is the owner but not yet a
    player: they set up the roles first, then join and draw a role like everyone else."""
    name: str = Field(min_length=1, max_length=60)
    size: int = Field(5, ge=1, le=20)


@app.post("/api/trips")
def create_trip(body: TripIn, ft_session: str | None = Cookie(None)):
    with pool.connection() as c, c.cursor() as cur:
        user = need_user(cur, ft_session)
        cur.execute("SELECT pg_advisory_xact_lock(hashtext('trips:' || %s))", (str(user["id"]),))  # quota race
        cur.execute(
            """SELECT count(*) AS n FROM trip_admins a JOIN trips t ON t.id = a.trip_id
               WHERE a.user_id = %s AND a.role = 'owner' AND t.archived_at IS NULL""",
            (user["id"],),
        )
        max_trips = limits(user["tier"])["trips"]
        if cur.fetchone()["n"] >= max_trips:
            raise err(409, f"สร้างทริปได้สูงสุด {max_trips} ทริป ลบทริปเก่าก่อน")
        cap = limits(user["tier"])["players"]
        if body.size > cap:
            raise err(422, f"ทริปละไม่เกิน {cap} คน")
        code = new_code(cur)
        # score_range doubles as "how many people this trip is planned for"
        cur.execute("INSERT INTO trips (code, name, created_by, score_range) VALUES (%s, %s, %s, %s) RETURNING id",
                    (code, body.name.strip(), user["id"], body.size))
        tid = cur.fetchone()["id"]
        cur.execute("INSERT INTO trip_admins (trip_id, user_id, role) VALUES (%s, %s, 'owner')", (tid, user["id"]))
        sync_roles(cur, tid)
        apply_roles(cur, tid, SIZE_ORDER[:body.size])
    return {"ok": True, "code": code}


t = APIRouter(prefix="/api/t/{code}")


@t.get("")
def trip_info(code: str):
    """Is this a live trip? Name only: the landing page shows it before sign-in."""
    with pool.connection() as c, c.cursor() as cur:
        cur.execute("SELECT name FROM trips WHERE code = %s AND archived_at IS NULL", (code,))
        row = cur.fetchone()
    if not row:
        raise err(404, "ไม่มีทริปนี้ ลองเช็กลิงก์อีกที")
    return {"code": code, "name": row["name"]}


# ---------- trip: public (signed-in) ----------

@t.get("/state")
def state(r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r)
        tid, admin, me = ctx.tid, ctx.admin, ctx.me
        score_day, scores = today_scores(cur, ctx.trip)
        cur.execute("SELECT * FROM roles WHERE trip_id = %s ORDER BY sort", (tid,))
        roles = cur.fetchall()
        cur.execute(
            """SELECT id, user_id, name, gender, role_id, flipped
               FROM players WHERE trip_id = %s ORDER BY created_at""",
            (tid,),
        )
        players = cur.fetchall()
        slots = free_slots(cur, tid)
        max_players = trip_limits(cur, tid)["players"]
        current = active_poll(cur, tid)
        cur.execute("SELECT * FROM polls WHERE trip_id = %s AND status = 'closed' ORDER BY id DESC LIMIT %s",
                    (tid, HISTORY_LIMIT))
        closed = cur.fetchall()
        ids = [p["id"] for p in closed] + ([current["id"]] if current else [])
        cur.execute(
            """SELECT id, poll_id, name, photo_rev, (photo_key IS NOT NULL OR photo IS NOT NULL) AS has_photo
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
        admins = []
        if admin:
            cur.execute(
                """SELECT a.user_id, a.role, u.display_name FROM trip_admins a JOIN users u ON u.id = a.user_id
                   WHERE a.trip_id = %s ORDER BY a.added_at""",
                (tid,),
            )
            admins = cur.fetchall()

    needed = {me["role_id"]} if me else set()
    photo_base = f"/api/t/{ctx.trip['code']}/options"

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
                 "photo": f"{photo_base}/{o['id']}/photo?v={o['photo_rev']}" if o["has_photo"] else None}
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
        "trip": {"code": ctx.trip["code"], "name": ctx.trip["name"]},
        "user": user_out(ctx.user),
        "is_admin": admin,
        "is_owner": ctx.owner,
        "score_day": score_day,
        "score_range": ctx.trip["score_range"],
        "score_mode": ctx.trip["score_mode"],
        "free_slots": len(slots),
        "max_players": max_players,
        "roles": [
            {**{k: r[k] for k in ("id", "name_m", "name_f", "count", "enabled", "duty", "fixed_score")},
             # today's score only for your own role: the rest would expose a friend's weight
             "score": scores.get(r["id"], 0) if me and me["role_id"] == r["id"] else None}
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
        out["admin"] = {
            "held": sorted({p["role_id"] for p in players}),
            "uploads": storage.enabled(),  # option photos need S3
            "admins": [{"user_id": str(a["user_id"]), "role": a["role"], "name": a["display_name"]} for a in admins],
            # players signed in with LINE who aren't admins yet: candidates for "make admin"
            "promotable": [{"user_id": str(p["user_id"]), "name": p["name"]} for p in players
                           if p["user_id"] and p["user_id"] not in {a["user_id"] for a in admins}],
        }
    return out


class JoinIn(BaseModel):
    name: str = Field(min_length=1, max_length=12)
    gender: str = Field(pattern="^[mf]$")
    avoid: list[str] = Field(default_factory=list, max_length=MAX_AVOID)  # role ids not to draw


@t.post("/join")
def join(body: JoinIn, r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r, lock=True)
        if ctx.me:
            raise err(409, "คุณอยู่ในทริปนี้แล้ว")
        add_player(cur, ctx.tid, ctx.user["id"], body.name, body.gender, body.avoid)
    return {"ok": True}


@t.post("/flip")
def flip(r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r)
        cur.execute("UPDATE players SET flipped = true WHERE id = %s", (need_player(ctx)["id"],))
    return {"ok": True}


class VoteIn(BaseModel):
    option_id: int


@t.post("/vote")
def vote(body: VoteIn, r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r, lock=True)  # one vote at a time: exactly one voter sees "everyone has voted"
        me = need_player(ctx)
        cur.execute(
            """SELECT o.poll_id FROM options o JOIN polls p ON p.id = o.poll_id
               WHERE o.id = %s AND p.trip_id = %s AND p.status = 'open'""",
            (body.option_id, ctx.tid),
        )
        row = cur.fetchone()
        if not row:
            raise err(409, "เรื่องนี้ปิดโหวตแล้ว หรือไม่มีตัวเลือกนี้")
        _, scores = today_scores(cur, ctx.trip)
        cur.execute(
            """INSERT INTO votes (poll_id, player_id, option_id, weight, role_id, player_name, gender)
               VALUES (%s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (poll_id, player_id) DO NOTHING""",
            (row["poll_id"], me["id"], body.option_id, scores.get(me["role_id"], 0),
             me["role_id"], me["name"], me["gender"]),
        )
        if cur.rowcount == 0:
            raise err(409, "คุณโหวตเรื่องนี้ไปแล้ว แก้ไม่ได้")
        finish_if_complete(cur, ctx.tid, row["poll_id"])
    return {"ok": True}


@t.get("/options/{oid}/photo")
def photo(oid: int, r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r)
        row = get_option(cur, ctx.tid, oid)
    data = None
    if row["photo_key"] and storage.enabled():
        data = storage.get(row["photo_key"])
    elif row["photo"] is not None:  # legacy bytea, until scripts/move_option_photos.py has run
        data = bytes(row["photo"])
    if data is None:
        raise err(404, "ไม่มีรูป")
    return Response(data, media_type=row["photo_mime"],
                    headers={"Cache-Control": "private, max-age=31536000, immutable"})


def photo_keys(cur, where: str, params: tuple) -> list[str]:
    """S3 keys of option photos under `where` (on polls p / options o), to delete after commit.
    FOR UPDATE: a concurrent upload then waits for this transaction and finds its option gone (no orphan)."""
    cur.execute(sql.SQL("SELECT o.photo_key FROM options o JOIN polls p ON p.id = o.poll_id "
                        "WHERE o.photo_key IS NOT NULL AND ") + sql.SQL(where) + sql.SQL(" FOR UPDATE OF o"), params)
    return [row["photo_key"] for row in cur.fetchall()]


# ---------- trip: คิดเงิน (bill) ----------
# One bill per trip. Amounts are satang (int). Flow: add expenses -> everyone presses "ยืนยัน"
# -> suggested transfers appear -> only the receiver presses "ได้รับแล้ว". See docs/spec/bill.md.

MAX_AMOUNT = 10_000_000_00  # 10M baht


def bill_actor(ctx: Ctx) -> None:
    """Players and admins of the trip only."""
    if not ctx.me and not ctx.admin:
        raise err(403, "ยังไม่ได้เข้าทริปนี้")


def bill_has_payments(cur, tid: int) -> bool:
    cur.execute("SELECT EXISTS (SELECT 1 FROM bill_payments WHERE trip_id = %s) AS x", (tid,))
    return cur.fetchone()["x"]


def bill_changed(cur, tid: int) -> None:
    """Expenses changed: every confirmation is void. Refused once a transfer is marked paid."""
    if bill_has_payments(cur, tid):
        raise err(409, "มีคนกดได้รับเงินแล้ว แก้บิลไม่ได้ ให้ยกเลิก \"ได้รับแล้ว\" ก่อน")
    cur.execute("DELETE FROM bill_confirms WHERE trip_id = %s", (tid,))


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


def bill_state(cur, tid: int) -> dict:
    """Everything the bill shows, computed server-side in satang (integers only, never floats)."""
    cur.execute("SELECT id, name FROM players WHERE trip_id = %s ORDER BY name", (tid,))
    players = cur.fetchall()
    cur.execute("SELECT * FROM expenses WHERE trip_id = %s ORDER BY created_at DESC, id DESC", (tid,))
    exps = cur.fetchall()
    cur.execute("SELECT * FROM expense_shares WHERE trip_id = %s", (tid,))
    shares: dict[int, dict[str, int]] = {}
    for s in cur.fetchall():
        shares.setdefault(s["expense_id"], {})[str(s["player_id"])] = s["share"]
    cur.execute("SELECT player_id FROM bill_confirms WHERE trip_id = %s", (tid,))
    confirmed = {str(row["player_id"]) for row in cur.fetchall()}
    cur.execute("SELECT * FROM bill_payments WHERE trip_id = %s", (tid,))
    paid = {(str(row["from_id"]), str(row["to_id"])): row for row in cur.fetchall()}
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
    for tr in transfers:
        p = paid.get((tr["from"], tr["to"]))
        tr["paid"] = bool(p and p["amount"] == tr["amount"])
    return {"players": players, "exps": exps, "shares": shares, "confirmed": confirmed, "paid": paid,
            "paid_sum": paid_sum, "owe_sum": owe_sum, "net": net, "involved": involved,
            "all_ok": all_ok, "transfers": transfers}


@t.get("/bill")
def get_bill(r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r)
        bill_actor(ctx)
        me = ctx.me
        b = bill_state(cur, ctx.tid)
        donate = donate_offer(cur, ctx, b)
    players, exps, shares, confirmed, paid = b["players"], b["exps"], b["shares"], b["confirmed"], b["paid"]
    paid_sum, owe_sum, net, involved = b["paid_sum"], b["owe_sum"], b["net"], b["involved"]
    all_ok, transfers = b["all_ok"], b["transfers"]
    base = f"/api/t/{ctx.trip['code']}/expenses"
    return {
        "me": me and str(me["id"]),
        "admin": ctx.admin,
        "players": [{"id": str(p["id"]), "name": p["name"]} for p in players],
        "expenses": [
            {"id": e["id"], "title": e["title"], "amount": e["amount"], "payer": str(e["payer_id"]),
             "mode": e["split_mode"], "note": e["note"], "shares": shares.get(e["id"], {}),
             "mine": bool(me and e["created_by"] == me["id"]), "at": e["created_at"].isoformat(),
             "receipt": f"{base}/{e['id']}/receipt?v={e['receipt_key'][-12:]}" if e["receipt_key"] else None}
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
        "donate": donate,
    }


class ExpenseIn(BaseModel):
    title: str = Field(min_length=1, max_length=60)
    amount: int = Field(gt=0, le=MAX_AMOUNT)          # satang
    payer_id: uuid.UUID
    mode: str = Field(pattern="^(equal|custom)$")
    shares: dict[uuid.UUID, int]                      # equal: {player: anything}; custom: {player: satang}
    note: str = Field("", max_length=200)


def split_shares(cur, tid: int, body: ExpenseIn) -> dict[uuid.UUID, int]:
    ids = list(body.shares)
    cur.execute("SELECT id FROM players WHERE trip_id = %s AND id = ANY(%s) ORDER BY name",
                (tid, ids + [body.payer_id]))
    known = [row["id"] for row in cur.fetchall()]
    if body.payer_id not in known or any(i not in known for i in ids):
        raise err(400, "มีชื่อที่ไม่อยู่ในทริปแล้ว รีเฟรชแล้วลองใหม่")
    if body.mode == "equal":
        who = [i for i in known if i in body.shares]  # sorted by name: the extra satang go to the first ones
        if not who:
            raise err(400, "เลือกคนหารอย่างน้อย 1 คน")
        q, rem = divmod(body.amount, len(who))
        return {p: q + (1 if n < rem else 0) for n, p in enumerate(who)}
    out = {p: s for p, s in body.shares.items() if s}
    if any(s < 0 for s in out.values()) or not out:
        raise err(400, "ใส่ยอดของแต่ละคนให้ถูก")
    if sum(out.values()) != body.amount:
        raise err(400, "ยอดรายคนรวมกันไม่เท่ากับยอดรวม")
    return out


def save_expense(cur, tid: int, eid: int, body: ExpenseIn) -> None:
    sh = split_shares(cur, tid, body)
    cur.execute("DELETE FROM expense_shares WHERE trip_id = %s AND expense_id = %s", (tid, eid))
    for p, s in sh.items():
        cur.execute("INSERT INTO expense_shares (trip_id, expense_id, player_id, share) VALUES (%s, %s, %s, %s)",
                    (tid, eid, p, s))


def own_expense(cur, ctx: Ctx, eid: int) -> None:
    cur.execute("SELECT created_by FROM expenses WHERE id = %s AND trip_id = %s", (eid, ctx.tid))
    row = cur.fetchone()
    if not row:
        raise err(404, "ไม่มีรายการนี้")
    if not ctx.admin and not (ctx.me and row["created_by"] == ctx.me["id"]):
        raise err(403, "แก้หรือลบได้เฉพาะคนที่เพิ่มรายการนี้ หรือแอดมิน")


@t.post("/expenses")
def add_expense(body: ExpenseIn, r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r, lock=True)
        bill_actor(ctx)
        bill_changed(cur, ctx.tid)
        split_shares(cur, ctx.tid, body)  # validate before the insert (payer must be in this trip)
        cur.execute(
            """INSERT INTO expenses (trip_id, title, amount, payer_id, split_mode, note, created_by)
               VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id""",
            (ctx.tid, body.title.strip(), body.amount, body.payer_id, body.mode, body.note.strip(),
             ctx.me and ctx.me["id"]),
        )
        eid = cur.fetchone()["id"]
        save_expense(cur, ctx.tid, eid, body)
    return {"ok": True, "id": eid}


@t.put("/expenses/{eid}")
def edit_expense(eid: int, body: ExpenseIn, r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r, lock=True)
        bill_actor(ctx)
        own_expense(cur, ctx, eid)
        bill_changed(cur, ctx.tid)
        split_shares(cur, ctx.tid, body)
        cur.execute(
            """UPDATE expenses SET title = %s, amount = %s, payer_id = %s, split_mode = %s, note = %s
               WHERE id = %s AND trip_id = %s""",
            (body.title.strip(), body.amount, body.payer_id, body.mode, body.note.strip(), eid, ctx.tid),
        )
        save_expense(cur, ctx.tid, eid, body)
    return {"ok": True}


@t.delete("/expenses/{eid}")
def delete_expense(eid: int, r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r, lock=True)
        bill_actor(ctx)
        own_expense(cur, ctx, eid)
        bill_changed(cur, ctx.tid)
        cur.execute("DELETE FROM expenses WHERE id = %s AND trip_id = %s RETURNING receipt_key", (eid, ctx.tid))
        old = cur.fetchone()["receipt_key"]
    storage.delete([old])  # after commit
    return {"ok": True}


def receipt_key(cur, ctx: Ctx, eid: int, mime: str) -> str:
    """receipts/trip=<code>/round=<n>/dt=<expense date>/expense=<id>/<upload time>-<rand>.<ext> (Asia/Bangkok)"""
    cur.execute(
        """SELECT to_char(created_at AT TIME ZONE 'Asia/Bangkok', 'YYYY-MM-DD') AS dt,
                  to_char(now() AT TIME ZONE 'Asia/Bangkok', 'YYYYMMDD-HH24MISS') AS ts
           FROM expenses WHERE id = %s AND trip_id = %s""",
        (eid, ctx.tid),
    )
    row = cur.fetchone()
    return (f"receipts/trip={ctx.trip['code']}/round={ctx.trip['bill_round']}/dt={row['dt']}/expense={eid}/"
            f"{row['ts']}-{secrets.token_hex(3)}.{mime.split('/')[1]}")


def receipt_store(cur, tid: int, eid: int, key: str | None, mime: str | None) -> str | None:
    """Point the expense at a new receipt (or none); returns the old key to delete after commit."""
    cur.execute("SELECT receipt_key FROM expenses WHERE id = %s AND trip_id = %s FOR UPDATE", (eid, tid))
    old = cur.fetchone()["receipt_key"]
    cur.execute("UPDATE expenses SET receipt_key = %s, receipt_mime = %s WHERE id = %s", (key, mime, eid))
    return old


@t.put("/expenses/{eid}/receipt")
async def upload_receipt(eid: int, request: Request, r: TripReq = Depends()):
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
        ctx = open_trip(cur, r)
        bill_actor(ctx)
        own_expense(cur, ctx, eid)
        key = receipt_key(cur, ctx, eid, mime)
    storage.put(key, data, mime)
    with pool.connection() as c, c.cursor() as cur:
        cur.execute("SELECT 1 FROM expenses WHERE id = %s AND trip_id = %s", (eid, ctx.tid))
        if not cur.fetchone():  # deleted while uploading
            storage.delete([key])
            raise err(404, "ไม่มีรายการนี้")
        old = receipt_store(cur, ctx.tid, eid, key, mime)
    storage.delete([old])
    return {"ok": True}


@t.delete("/expenses/{eid}/receipt")
def delete_receipt(eid: int, r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r)
        bill_actor(ctx)
        own_expense(cur, ctx, eid)
        old = receipt_store(cur, ctx.tid, eid, None, None)
    storage.delete([old])
    return {"ok": True}


@t.get("/expenses/{eid}/receipt")
def get_receipt(eid: int, r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r)
        bill_actor(ctx)  # players and admins of this trip only
        cur.execute("SELECT receipt_key, receipt_mime FROM expenses WHERE id = %s AND trip_id = %s", (eid, ctx.tid))
        row = cur.fetchone()
    data = row and row["receipt_key"] and storage.enabled() and storage.get(row["receipt_key"])
    if not data:
        raise err(404, "ไม่มีรูป")
    return Response(data, media_type=row["receipt_mime"],
                    headers={"Cache-Control": "private, max-age=31536000, immutable"})


class OnIn(BaseModel):
    on: bool


@t.post("/bill/confirm")
def confirm_bill(body: OnIn, r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r, lock=True)
        me = need_player(ctx)
        if body.on:
            cur.execute("INSERT INTO bill_confirms (trip_id, player_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                        (ctx.tid, me["id"]))
        else:
            if bill_has_payments(cur, ctx.tid):
                raise err(409, "มีคนกดได้รับเงินแล้ว ยกเลิกยืนยันไม่ได้")
            cur.execute("DELETE FROM bill_confirms WHERE trip_id = %s AND player_id = %s", (ctx.tid, me["id"]))
    return {"ok": True}


class PayIn(BaseModel):
    from_id: uuid.UUID
    to_id: uuid.UUID
    amount: int | None = None  # ignored: the server stores its own computed transfer amount
    on: bool


@t.post("/bill/paid")
def mark_paid(body: PayIn, r: TripReq = Depends()):
    """Only the receiver marks a suggested transfer as received / not received (admins too: they play in the trip)."""
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r, lock=True)
        bill_actor(ctx)
        if not ctx.me or ctx.me["id"] != body.to_id:
            raise err(403, "กดได้เฉพาะคนรับเงิน")
        if body.on:
            cur.execute("SELECT count(*) AS n FROM players WHERE trip_id = %s AND id IN (%s, %s)",
                        (ctx.tid, body.from_id, body.to_id))
            if cur.fetchone()["n"] != 2:
                raise err(400, "มีชื่อที่ไม่อยู่ในทริปแล้ว รีเฟรชแล้วลองใหม่")
            want = (str(body.from_id), str(body.to_id))
            match = [x for x in bill_state(cur, ctx.tid)["transfers"] if (x["from"], x["to"]) == want]
            if not match:
                raise err(409, "รายการโอนนี้เปลี่ยนไปแล้ว รีเฟรชแล้วลองใหม่")
            amount = match[0]["amount"]
            cur.execute(
                """INSERT INTO bill_payments (trip_id, from_id, to_id, amount, paid_by) VALUES (%s, %s, %s, %s, %s)
                   ON CONFLICT (trip_id, from_id, to_id) DO UPDATE SET amount = EXCLUDED.amount,
                   paid_by = EXCLUDED.paid_by, paid_at = now()""",
                (ctx.tid, body.from_id, body.to_id, amount, ctx.me["id"]),
            )
        else:
            cur.execute("DELETE FROM bill_payments WHERE trip_id = %s AND from_id = %s AND to_id = %s",
                        (ctx.tid, body.from_id, body.to_id))
    return {"ok": True}


def bill_in_use(cur, tid: int, pid: uuid.UUID) -> bool:
    """The player pays for or shares in an expense: removing them would break the bill."""
    cur.execute(
        """SELECT EXISTS (SELECT 1 FROM expenses WHERE trip_id = %(t)s AND payer_id = %(p)s)
               OR EXISTS (SELECT 1 FROM expense_shares WHERE trip_id = %(t)s AND player_id = %(p)s) AS x""",
        {"t": tid, "p": pid},
    )
    return cur.fetchone()["x"]


# ---------- trip admin: trip, admins, roles ----------

# ---------- "สรุปทริป": donation prompt (docs/spec/donate.md) ----------

def promptpay_payload(phone: str, satang: int) -> str:
    """EMVCo / Thai QR payload: PromptPay to a mobile number with a fixed amount."""
    def f(tag: str, val: str) -> str:
        return f"{tag}{len(val):02d}{val}"
    target = "0066" + phone[1:] if phone.startswith("0") else phone  # 13 digits for a mobile number
    body = (f("00", "01") + f("01", "12") + f("29", f("00", "A000000677010111") + f("01", target))
            + f("53", "764") + f("54", f"{satang // 100}.{satang % 100:02d}") + f("58", "TH") + "6304")
    crc = 0xFFFF  # CRC-16/CCITT-FALSE over everything up to and including "6304"
    for byte in body.encode():
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else crc << 1
            crc &= 0xFFFF
    return body + f"{crc:04X}"


def donate_amount(cur, tid: int) -> tuple[int, int]:
    cur.execute("SELECT count(*) AS n FROM players WHERE trip_id = %s", (tid,))
    n = cur.fetchone()["n"]
    return n, n * DONATE_PER_HEAD


def donate_offer(cur, ctx: Ctx, b: dict) -> dict | None:
    """What the "สรุปทริป" card shows to everyone in the trip, or None when it isn't offered: no PromptPay
    number set, the bill isn't confirmed by everyone yet, or the trip was used too little (fewer than 3 opened
    polls and fewer than 3 expenses). Once offered it stays, also after an answer ("answer" says which)."""
    if not PROMPTPAY_ID or not b["all_ok"]:
        return None
    cur.execute("SELECT count(*) AS n FROM polls WHERE trip_id = %s AND status <> 'draft'", (ctx.tid,))
    if cur.fetchone()["n"] < DONATE_MIN_USE and len(b["exps"]) < DONATE_MIN_USE:
        return None
    n, amount = donate_amount(cur, ctx.tid)
    if not n:
        return None
    return {"players": n, "per_head": DONATE_PER_HEAD, "amount": amount, "answer": ctx.trip["donation"],
            "qr": f"/api/t/{ctx.trip['code']}/donate/qr.svg?a={amount}"}


def need_offer(cur, ctx: Ctx) -> dict:
    """The donate endpoints work only while the card is offered (same rules as the bill's "donate")."""
    bill_actor(ctx)
    offer = donate_offer(cur, ctx, bill_state(cur, ctx.tid)) if PROMPTPAY_ID else None
    if not offer:
        raise err(404, "ยังไม่มีการ์ดบริจาคในทริปนี้")
    return offer


@t.get("/donate/qr.svg")
def donate_qr(a: int, r: TripReq = Depends()):
    """a = the amount the card shows (satang). The QR uses it, not a fresh head count, so the QR always matches
    the label even if someone joined since; only whole multiples of the per-head amount up to the trip's cap."""
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r)
        need_offer(cur, ctx)
        cap = trip_limits(cur, ctx.tid)["players"]
    if a <= 0 or a % DONATE_PER_HEAD or a > cap * DONATE_PER_HEAD:
        raise err(400, "ยอดไม่ถูกต้อง รีเฟรชแล้วลองใหม่")
    amount = a
    out = io.BytesIO()  # a standalone SVG (with xmlns): svg_inline() can't be shown through <img>
    segno.make(promptpay_payload(PROMPTPAY_ID, amount), error="m").save(out, kind="svg", scale=6, border=2,
                                                                             xmldecl=False)
    return Response(out.getvalue(), media_type="image/svg+xml", headers={"Cache-Control": "no-store"})


class DonateIn(BaseModel):
    answer: str = Field(pattern="^(yes|later)$")


@t.post("/donate")
def donate(body: DonateIn, r: TripReq = Depends()):
    """Anyone in the trip answers the "สรุปทริป" card for the whole trip. Only the answer is kept (the money goes
    through the QR). "later" can still become "yes"; "yes" is final."""
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r, lock=True)
        need_offer(cur, ctx)
        if ctx.trip["donation"] == "yes":
            raise err(409, "ทริปนี้บริจาคไปแล้ว ขอบคุณค่ะ")
        cur.execute("UPDATE trips SET donation = %s, donation_at = now() WHERE id = %s", (body.answer, ctx.tid))
    return {"ok": True}


class TripPatchIn(BaseModel):
    name: str | None = Field(None, min_length=1, max_length=60)
    score_range: int | None = Field(None, ge=1, le=20)
    score_mode: str | None = Field(None, pattern="^(random|fixed)$")


@t.patch("")
def patch_trip(body: TripPatchIn, r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r, lock=True)
        need_admin(ctx)
        tid = ctx.tid
        if body.name is not None:
            cur.execute("UPDATE trips SET name = %s WHERE id = %s", (body.name.strip(), tid))
        if body.score_mode is not None:
            # one set of weights per vote: never switch while a poll is open
            if poll_is_open(cur, tid):
                raise err(409, "มีเรื่องเปิดโหวตอยู่ ปิดโหวตก่อนแล้วค่อยเปลี่ยนวิธีให้คะแนน")
            cur.execute("UPDATE trips SET score_mode = %s WHERE id = %s", (body.score_mode, tid))
        if body.score_range is not None and body.score_range != ctx.trip["score_range"]:
            # In random mode the range sets the daily draw: never change it while a poll is open, so a
            # vote keeps one set of weights (same rule as score_mode / fixed_score). Fixed mode only uses
            # it as the planned headcount, so it stays editable there.
            random_mode = (body.score_mode or ctx.trip["score_mode"]) == "random"
            if random_mode and poll_is_open(cur, tid):
                raise err(409, "มีเรื่องเปิดโหวตอยู่ ปิดโหวตก่อนแล้วค่อยเปลี่ยนจำนวนคน (ใช้กำหนดช่วงคะแนนสุ่ม)")
            cur.execute("UPDATE trips SET score_range = %s WHERE id = %s", (body.score_range, tid))
            if random_mode:  # redraw today's scores with the new range on the next request
                cur.execute(f"DELETE FROM daily_scores WHERE trip_id = %s AND day = {TODAY}", (tid,))
    return {"ok": True}


class DeleteTripIn(BaseModel):
    confirm: str  # must repeat the trip code


@t.delete("")
def delete_trip(body: DeleteTripIn, r: TripReq = Depends()):
    """Owner only: delete the trip with everything in it, and its receipt and option photo files."""
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r, lock=True)
        if not ctx.owner:
            raise err(403, "ลบทริปได้เฉพาะเจ้าของทริป")
        if body.confirm != ctx.trip["code"]:
            raise err(400, "พิมพ์รหัสทริปให้ตรงเพื่อยืนยัน")
        cur.execute("SELECT receipt_key FROM expenses WHERE trip_id = %s AND receipt_key IS NOT NULL", (ctx.tid,))
        keys = [row["receipt_key"] for row in cur.fetchall()] + photo_keys(cur, "p.trip_id = %s", (ctx.tid,))
        # votes/options go with polls; shares/confirms/payments must go before players (composite FKs)
        for table in ("bill_payments", "bill_confirms", "expense_shares", "expenses", "polls"):
            cur.execute(sql.SQL("DELETE FROM {} WHERE trip_id = %s").format(sql.Identifier(table)), (ctx.tid,))
        cur.execute("DELETE FROM trips WHERE id = %s", (ctx.tid,))
    storage.delete(keys)
    return {"ok": True}


class AdminIn(BaseModel):
    user_id: uuid.UUID


@t.post("/admins")
def add_admin(body: AdminIn, r: TripReq = Depends()):
    """Owner makes a player of this trip (signed in with LINE) an admin."""
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r, lock=True)
        if not ctx.owner:
            raise err(403, "เพิ่มแอดมินได้เฉพาะเจ้าของทริป")
        cur.execute("SELECT 1 FROM players WHERE trip_id = %s AND user_id = %s", (ctx.tid, body.user_id))
        if not cur.fetchone():
            raise err(404, "คนนี้ยังไม่ได้อยู่ในทริปนี้")
        cur.execute(
            "INSERT INTO trip_admins (trip_id, user_id, role) VALUES (%s, %s, 'admin') ON CONFLICT DO NOTHING",
            (ctx.tid, body.user_id),
        )
    return {"ok": True}


@t.delete("/admins/{uid}")
def remove_admin(uid: uuid.UUID, r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r, lock=True)
        if not ctx.owner:
            raise err(403, "ถอดแอดมินได้เฉพาะเจ้าของทริป")
        cur.execute("DELETE FROM trip_admins WHERE trip_id = %s AND user_id = %s AND role = 'admin'", (ctx.tid, uid))
        if cur.rowcount == 0:
            raise err(404, "ไม่มีแอดมินคนนี้ (เจ้าของทริปถอดไม่ได้)")
    return {"ok": True}


class RoleIn(BaseModel):
    name_m: str | None = Field(None, min_length=1, max_length=60)
    name_f: str | None = Field(None, min_length=1, max_length=60)
    count: int | None = Field(None, ge=0, le=20)
    enabled: bool | None = None
    fixed_score: int | None = Field(None, ge=-20, le=20)


@t.patch("/roles/{rid}")
def patch_role(rid: str, body: RoleIn, r: TripReq = Depends()):
    fields = body.model_dump(exclude_none=True)
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r, lock=True)
        need_admin(ctx)
        if not fields:
            return {"ok": True}
        held = holders(cur, ctx.tid)
        if fields.get("enabled") is False and rid in held:
            raise err(409, "มีคนได้อาชีพนี้แล้ว ปิดไม่ได้ ต้องเอาคนที่ถือบทนี้ออกจากทริปก่อน")
        if "count" in fields and fields["count"] < held.get(rid, 0):
            raise err(409, f"มีคนได้อาชีพนี้แล้ว {held[rid]} คน ลดจำนวนช่องให้น้อยกว่านั้นไม่ได้")
        if "fixed_score" in fields and poll_is_open(cur, ctx.tid):
            raise err(409, "มีเรื่องเปิดโหวตอยู่ ปิดโหวตก่อนแล้วค่อยแก้คะแนน")
        sets = ", ".join(f"{k} = %({k})s" for k in fields)  # keys come from the pydantic model, not the client
        cur.execute(f"UPDATE roles SET {sets} WHERE trip_id = %(tid)s AND id = %(rid)s",
                    {**fields, "tid": ctx.tid, "rid": rid})
        if cur.rowcount == 0:
            raise err(404, "ไม่มีอาชีพนี้")
    return {"ok": True}


class PresetIn(BaseModel):
    preset: str = Field(pattern="^(p5|p10|all)$")


def apply_preset(cur, tid: int, name: str) -> int:
    """Enable the preset's roles (1 slot each; "all" = every role at its roles.json count)."""
    return apply_roles(cur, tid, None if name == "all" else PRESETS[name])


def apply_roles(cur, tid: int, ids: list[str] | None) -> int:
    """Enable exactly these roles, 1 slot each (None = every role at its roles.json count).
    A role someone already holds is never switched off. Returns how many were kept on that way."""
    counts = {r["id"]: r["count"] for r in roles_json()}
    held = holders(cur, tid)
    cur.execute("SELECT id FROM roles WHERE trip_id = %s", (tid,))
    skipped = 0
    name = "all" if ids is None else ""
    for rid in [row["id"] for row in cur.fetchall()]:
        want = ids is None or rid in ids
        if not want and rid in held:
            skipped += 1
            continue
        count = max(counts.get(rid, 1) if name == "all" else 1, held.get(rid, 0))  # never below its holders
        cur.execute(
            """UPDATE roles SET enabled = %s, count = CASE WHEN %s THEN %s ELSE count END
               WHERE trip_id = %s AND id = %s""",
            (want, want, count, tid, rid),
        )
    return skipped


@t.post("/roles/preset")
def preset(body: PresetIn, r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r, lock=True)
        need_admin(ctx)
        return {"ok": True, "skipped": apply_preset(cur, ctx.tid, body.preset)}


@t.post("/roles/shuffle")
def shuffle_roles(r: TripReq = Depends()):
    """Deal the roles the players hold out again at random, so that (where possible) nobody keeps theirs.
    Players, the bill and past votes stay: only players.role_id changes, and a changed card turns face down.
    The bill points at players, not roles, so it is not involved."""
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r, lock=True)
        need_admin(ctx)
        if poll_is_open(cur, ctx.tid):
            raise err(409, "มีเรื่องที่กำลังโหวตอยู่ ปิดโหวตก่อนแล้วค่อยสลับบทบาท")
        cur.execute("SELECT id, role_id FROM players WHERE trip_id = %s ORDER BY id", (ctx.tid,))
        players = cur.fetchall()
        held = [p["role_id"] for p in players]
        if len(set(held)) < 2:
            raise err(409, "ต้องมีผู้เล่นอย่างน้อย 2 คนที่ถือบทต่างกัน ถึงจะสลับได้")
        rng, best = secrets.SystemRandom(), None
        for _ in range(200):  # random deals; keep the one where the fewest people keep their role (0 if possible)
            deal = held[:]
            rng.shuffle(deal)
            kept = sum(a == b for a, b in zip(held, deal))
            if best is None or kept < best[0]:
                best = (kept, deal)
            if not kept:
                break
        moves = [(str(p["id"]), p["role_id"], role) for p, role in zip(players, best[1]) if role != p["role_id"]]
        for pid, _, role in moves:
            cur.execute("UPDATE players SET role_id = %s, flipped = false WHERE id = %s", (role, pid))
    # the old roles are not stored anywhere else: this log line is how a bad shuffle gets undone by hand
    print(f"roles/shuffle trip={ctx.trip['code']} " + json.dumps([{"player": a, "from": b, "to": c} for a, b, c in moves]))
    return {"ok": True, "changed": len(moves)}


@t.delete("/players/{pid}")
def kick(pid: uuid.UUID, r: TripReq = Depends()):
    """Remove one player (e.g. typo in name). Their slot goes back in the pool."""
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r, lock=True)
        need_admin(ctx)
        tid = ctx.tid
        cur.execute("SELECT 1 FROM players WHERE id = %s AND trip_id = %s", (pid, tid))
        if not cur.fetchone():
            raise err(404, "ไม่มีชื่อนี้แล้ว")
        if bill_in_use(cur, tid, pid):
            raise err(409, "คนนี้มีรายการในบิล ลบหรือแก้รายการนั้นก่อน")
        cur.execute("DELETE FROM bill_payments WHERE trip_id = %(t)s AND (from_id = %(p)s OR to_id = %(p)s)",
                    {"t": tid, "p": pid})
        poll = active_poll(cur, tid)
        if poll and poll["status"] == "open":
            cur.execute("DELETE FROM votes WHERE poll_id = %s AND player_id = %s", (poll["id"], pid))
        cur.execute("DELETE FROM players WHERE id = %s AND trip_id = %s", (pid, tid))
        if poll and poll["status"] == "open":
            finish_if_complete(cur, tid, poll["id"])  # the one we were waiting for may have been removed
    return {"ok": True}


# ---------- trip admin: polls ----------

class TitleIn(BaseModel):
    title: str = Field(min_length=1, max_length=80)


@t.post("/polls")
def create_poll(body: TitleIn, r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r, lock=True)
        need_admin(ctx)
        if active_poll(cur, ctx.tid):
            raise err(409, "ยังมีเรื่องที่ไม่ได้ปิดอยู่ เปิดได้ทีละเรื่อง")
        cur.execute("INSERT INTO polls (trip_id, title) VALUES (%s, %s) RETURNING id", (ctx.tid, body.title.strip()))
        pid = cur.fetchone()["id"]
    return {"ok": True, "id": pid}


@t.patch("/polls/{pid}")
def rename_poll(pid: int, body: TitleIn, r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r)
        need_admin(ctx)
        cur.execute("UPDATE polls SET title = %s WHERE id = %s AND trip_id = %s", (body.title.strip(), pid, ctx.tid))
        if cur.rowcount == 0:
            raise err(404, "ไม่มีเรื่องนี้")
    return {"ok": True}


@t.delete("/polls/{pid}")
def delete_poll(pid: int, r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r, lock=True)
        need_admin(ctx)
        if get_poll(cur, ctx.tid, pid)["status"] != "draft":
            raise err(409, "ลบได้เฉพาะเรื่องที่ยังไม่เปิดโหวต")
        keys = photo_keys(cur, "p.id = %s AND p.trip_id = %s", (pid, ctx.tid))
        cur.execute("DELETE FROM polls WHERE id = %s AND trip_id = %s", (pid, ctx.tid))
    storage.delete(keys)
    return {"ok": True}


@t.post("/polls/{pid}/open")
def open_poll(pid: int, r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r, lock=True)
        need_admin(ctx)
        if get_poll(cur, ctx.tid, pid)["status"] != "draft":
            raise err(409, "เรื่องนี้เปิดไปแล้ว")
        cur.execute("SELECT count(*) AS n FROM options WHERE poll_id = %s", (pid,))
        n = cur.fetchone()["n"]
        if not MIN_OPTIONS <= n <= MAX_OPTIONS:
            raise err(409, f"ต้องมีตัวเลือก {MIN_OPTIONS} ถึง {MAX_OPTIONS} ตัวก่อนเปิดโหวต")
        # an open poll with nobody to vote could never be closed (close needs a vote)
        cur.execute("SELECT EXISTS (SELECT 1 FROM players WHERE trip_id = %s) AS x", (ctx.tid,))
        if not cur.fetchone()["x"]:
            raise err(409, "ยังไม่มีใครเข้าทริป เข้าทริปก่อนแล้วค่อยเปิดโหวต")
        cur.execute("UPDATE polls SET status = 'open' WHERE id = %s AND trip_id = %s", (pid, ctx.tid))
    return {"ok": True}


@t.post("/polls/{pid}/close")
def close_poll(pid: int, r: TripReq = Depends()):
    """Close voting now, before everyone has voted, and show the result of the votes so far."""
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r, lock=True)
        need_admin(ctx)
        if get_poll(cur, ctx.tid, pid)["status"] != "open":
            raise err(409, "เรื่องนี้ไม่ได้เปิดโหวตอยู่")
        if not vote_count(cur, pid):
            raise err(409, "ยังไม่มีใครโหวต ถ้าไม่ใช้เรื่องนี้แล้ว ให้ปล่อยไว้หรือรอโหวต")
        finish_poll(cur, ctx.tid, pid)
    return {"ok": True}


# ---------- trip admin: options ----------

class OptionIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)


class NewOptionIn(OptionIn):
    # how many options the client saw; a second tap (or a second tab) sending the same count is a duplicate
    expect: int | None = None


@t.post("/polls/{pid}/options")
def add_option(pid: int, body: NewOptionIn, r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r, lock=True)
        need_admin(ctx)
        options_editable(cur, get_poll(cur, ctx.tid, pid))
        cur.execute("SELECT count(*) AS n, coalesce(max(pos), -1) AS mx FROM options WHERE poll_id = %s", (pid,))
        row = cur.fetchone()
        if body.expect is not None and row["n"] != body.expect:
            return {"ok": True, "dup": True}
        if row["n"] >= MAX_OPTIONS:
            raise err(409, f"ตัวเลือกได้สูงสุด {MAX_OPTIONS} ตัว")
        cur.execute("INSERT INTO options (poll_id, pos, name) VALUES (%s,%s,%s)", (pid, row["mx"] + 1, body.name.strip()))
    return {"ok": True}


@t.patch("/options/{oid}")
def rename_option(oid: int, body: OptionIn, r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r)
        need_admin(ctx)
        get_option(cur, ctx.tid, oid)
        cur.execute("UPDATE options SET name = %s WHERE id = %s", (body.name.strip(), oid))
    return {"ok": True}


@t.delete("/options/{oid}")
def delete_option(oid: int, r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r, lock=True)
        need_admin(ctx)
        opt = get_option(cur, ctx.tid, oid)
        poll = get_poll(cur, ctx.tid, opt["poll_id"])
        options_editable(cur, poll)
        if poll["status"] == "open":
            cur.execute("SELECT count(*) AS n FROM options WHERE poll_id = %s", (poll["id"],))
            if cur.fetchone()["n"] <= MIN_OPTIONS:
                raise err(409, f"เปิดโหวตอยู่ ต้องมีอย่างน้อย {MIN_OPTIONS} ตัวเลือก")
        cur.execute("DELETE FROM options WHERE id = %s RETURNING photo_key", (oid,))
        gone = cur.fetchone()  # key as of the delete, not the earlier read: an upload may have landed in between
    storage.delete([gone["photo_key"]] if gone else [])
    return {"ok": True}


@t.put("/options/{oid}/photo")
async def upload_photo(oid: int, request: Request, r: TripReq = Depends()):
    """Raw image body. The browser already shrinks it to ≤800px JPEG before sending. Stored in S3 like receipts."""
    if not storage.enabled():
        raise err(503, "ยังไม่ได้ตั้งค่าที่เก็บไฟล์ (S3)")
    mime = request.headers.get("content-type", "").split(";")[0]
    if mime not in PHOTO_TYPES:
        raise err(415, "รองรับเฉพาะ JPEG, PNG, WebP")
    data = await request.body()
    if not data or len(data) > MAX_PHOTO:
        raise err(413, "รูปใหญ่เกิน 3 MB")
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r)
        need_admin(ctx)
        key = photo_key(cur, ctx, get_option(cur, ctx.tid, oid), mime)
    await run_in_threadpool(storage.put, key, data, mime)  # blocking boto3: keep it off the event loop
    with pool.connection() as c, c.cursor() as cur:
        cur.execute("SELECT photo_key FROM options WHERE id = %s FOR UPDATE", (oid,))
        row = cur.fetchone()
        if not row:  # deleted while uploading
            await run_in_threadpool(storage.delete, [key])
            raise err(404, "ไม่มีตัวเลือกนี้")
        cur.execute(
            """UPDATE options SET photo_key = %s, photo = NULL, photo_mime = %s, photo_rev = photo_rev + 1
               WHERE id = %s""",
            (key, mime, oid),
        )
    await run_in_threadpool(storage.delete, [row["photo_key"]])
    return {"ok": True}


def photo_key(cur, ctx: Ctx, opt: dict, mime: str) -> str:
    """photos/trip=<code>/poll=<id>/option=<id>/<upload time>-<rand>.<ext> (Asia/Bangkok)"""
    cur.execute("SELECT to_char(now() AT TIME ZONE 'Asia/Bangkok', 'YYYYMMDD-HH24MISS') AS ts")
    ts = cur.fetchone()["ts"]
    return (f"photos/trip={ctx.trip['code']}/poll={opt['poll_id']}/option={opt['id']}/"
            f"{ts}-{secrets.token_hex(3)}.{mime.split('/')[1]}")


# ---------- trip: เครื่องมือเที่ยว (my tools) ----------
# Private to one user inside one trip: personal expenses and a packing list. docs/spec/trip-tools.md
# Phrase cards are fixed text in the page. Nobody else (admins included) can read these rows.

# 10 currencies Thai travellers use most, plus baht. Live rates come from /api/fx; the user may edit the rate,
# and each expense keeps the rate it was saved with, so old totals never move.
CURRENCIES = ["THB", "JPY", "KRW", "CNY", "TWD", "HKD", "VND", "SGD", "MYR", "EUR", "USD"]
MY_CATEGORIES = ["กิน", "เดินทาง", "ช้อปปิ้ง", "ที่พัก", "อื่นๆ"]
CHECKLIST_SEED = {
    "เอกสาร": ["พาสปอร์ต", "ตั๋วเครื่องบิน/ที่พัก (เซฟไว้ในมือถือ)", "ประกันเดินทาง", "บัตรเครดิต/เงินสด", "สำเนาพาสปอร์ต"],
    "เสื้อผ้า": ["เสื้อ", "กางเกง/กระโปรง", "ชุดชั้นใน", "ถุงเท้า", "รองเท้า", "ชุดนอน", "เสื้อกันหนาว/กันฝน"],
    "ของใช้": ["แปรงสีฟัน ยาสีฟัน", "สบู่ แชมพู", "ครีมกันแดด", "ผ้าขนหนูผืนเล็ก", "ร่ม", "แว่นกันแดด"],
    "อุปกรณ์อิเล็กทรอนิกส์": ["มือถือ + สายชาร์จ", "พาวเวอร์แบงก์", "หัวปลั๊กแปลง", "หูฟัง", "ซิม/eSIM"],
    "ยา": ["ยาประจำตัว", "ยาแก้ปวด ลดไข้", "ยาแก้ท้องเสีย", "พลาสเตอร์", "ยาแก้แพ้", "ยาแก้เมารถ"],
}
FX_URL = "https://open.er-api.com/v6/latest/THB"  # free, no key, daily rates; covers all of CURRENCIES
FX_TTL = 6 * 3600
_fx: dict = {"at": 0.0, "rates": None, "updated": None}
_fx_lock = threading.Lock()


def fx_rates() -> dict:
    """Baht per 1 unit of each currency, cached FX_TTL. A failed fetch keeps serving the last good rates."""
    with _fx_lock:
        if _fx["rates"] and time.time() - _fx["at"] < FX_TTL:
            return _fx
        try:
            with urllib.request.urlopen(FX_URL, timeout=8) as resp:
                data = json.load(resp)
            per_thb = data["rates"]
            rates = {c: round(1 / float(per_thb[c]), 8) for c in CURRENCIES if c != "THB"}
            rates["THB"] = 1
            _fx.update(at=time.time(), rates=rates, updated=data.get("time_last_update_utc"))
        except (urllib.error.URLError, KeyError, ValueError, ZeroDivisionError, TimeoutError):
            if not _fx["rates"]:
                raise err(502, "ดึงอัตราแลกเปลี่ยนไม่ได้ตอนนี้ ใส่เรทเองได้")
        return _fx


@app.get("/api/fx")
def fx(ft_session: str | None = Cookie(None)):
    with pool.connection() as c, c.cursor() as cur:
        need_user(cur, ft_session)
    f = fx_rates()
    return {"rates": f["rates"], "updated": f["updated"], "source": "open.er-api.com"}


def need_member(ctx: Ctx) -> None:
    """Players and admins of the trip."""
    if not ctx.me and not ctx.admin:
        raise err(403, "ยังไม่ได้เข้าทริปนี้")


def my_expense_out(x: dict) -> dict:
    return {"id": x["id"], "title": x["title"], "amount": str(x["amount"]), "currency": x["currency"],
            "rate": str(x["rate"].normalize()), "thb": x["thb"], "category": x["category"],
            "spent_on": x["spent_on"].isoformat()}


def my_checklist(cur, tid: int, uid) -> list[dict]:
    cur.execute("SELECT id, category, label, done, custom FROM my_checklist WHERE trip_id = %s AND user_id = %s "
                "ORDER BY sort, id", (tid, uid))
    return cur.fetchall()


@t.get("/mine")
def mine(r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r)
        need_member(ctx)
        uid = ctx.user["id"]
        cur.execute("SELECT * FROM my_expenses WHERE trip_id = %s AND user_id = %s ORDER BY spent_on DESC, id DESC",
                    (ctx.tid, uid))
        expenses = [my_expense_out(x) for x in cur.fetchall()]
        # default currency: whatever this user saved last, in any trip
        cur.execute("SELECT currency FROM my_expenses WHERE user_id = %s ORDER BY created_at DESC LIMIT 1", (uid,))
        last = cur.fetchone()
        items = my_checklist(cur, ctx.tid, uid)
        if not items:  # first visit: copy the starter list in
            cur.execute("SELECT pg_advisory_xact_lock(hashtext('mycheck:' || %s || ':' || %s))", (ctx.tid, str(uid)))
            items = my_checklist(cur, ctx.tid, uid)
            if not items:
                rows = [(ctx.tid, uid, cat, label, i) for i, (cat, label) in
                        enumerate((cat, label) for cat, labels in CHECKLIST_SEED.items() for label in labels)]
                cur.executemany("INSERT INTO my_checklist (trip_id, user_id, category, label, sort) "
                                "VALUES (%s, %s, %s, %s, %s)", rows)
                items = my_checklist(cur, ctx.tid, uid)
    return {
        "expenses": expenses,
        "currency": last["currency"].strip() if last else "THB",
        "currencies": CURRENCIES,
        "categories": MY_CATEGORIES,
        "checklist": items,
        "checklist_categories": list(CHECKLIST_SEED),
    }


class MyExpenseIn(BaseModel):
    title: str = Field(min_length=1, max_length=40)
    amount: Decimal = Field(gt=0, le=Decimal(100000000000), decimal_places=2)
    currency: str
    rate: Decimal = Field(gt=0, le=Decimal(1000000))  # baht per unit; ignored for THB
    category: str
    spent_on: date | None = None


def my_expense_money(body: MyExpenseIn) -> tuple[Decimal, int]:
    """Validate and price one expense: (rate used, baht in satang)."""
    if body.currency not in CURRENCIES:
        raise err(422, "ไม่รองรับสกุลเงินนี้")
    if body.category not in MY_CATEGORIES:
        raise err(422, "ไม่มีหมวดนี้")
    rate = Decimal(1) if body.currency == "THB" else body.rate
    thb = int((body.amount * rate * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    if not 0 < thb <= MAX_AMOUNT:
        raise err(422, "ยอดต่อรายการต้องไม่เกิน 10,000,000 บาท")
    return rate, thb


@t.post("/mine/expenses")
def add_my_expense(body: MyExpenseIn, r: TripReq = Depends()):
    rate, thb = my_expense_money(body)
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r)
        need_member(ctx)
        cur.execute(
            f"""INSERT INTO my_expenses (trip_id, user_id, title, amount, currency, rate, thb, category, spent_on)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, COALESCE(%s, {TODAY})) RETURNING *""",
            (ctx.tid, ctx.user["id"], body.title.strip(), body.amount, body.currency, rate, thb,
             body.category, body.spent_on),
        )
        return my_expense_out(cur.fetchone())


@t.put("/mine/expenses/{eid}")
def edit_my_expense(eid: int, body: MyExpenseIn, r: TripReq = Depends()):
    rate, thb = my_expense_money(body)
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r)
        need_member(ctx)
        cur.execute(
            f"""UPDATE my_expenses SET title = %s, amount = %s, currency = %s, rate = %s, thb = %s, category = %s,
                       spent_on = COALESCE(%s, {TODAY})
                WHERE id = %s AND trip_id = %s AND user_id = %s RETURNING *""",
            (body.title.strip(), body.amount, body.currency, rate, thb, body.category, body.spent_on,
             eid, ctx.tid, ctx.user["id"]),
        )
        row = cur.fetchone()
        if not row:
            raise err(404, "ไม่มีรายการนี้")
        return my_expense_out(row)


@t.delete("/mine/expenses/{eid}")
def del_my_expense(eid: int, r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r)
        need_member(ctx)
        cur.execute("DELETE FROM my_expenses WHERE id = %s AND trip_id = %s AND user_id = %s",
                    (eid, ctx.tid, ctx.user["id"]))
        if not cur.rowcount:
            raise err(404, "ไม่มีรายการนี้")
    return {"ok": True}


class MyCheckIn(BaseModel):
    category: str
    label: str = Field(min_length=1, max_length=40)


class MyCheckPatch(BaseModel):
    done: bool


@t.post("/mine/checklist")
def add_my_check(body: MyCheckIn, r: TripReq = Depends()):
    if body.category not in CHECKLIST_SEED:
        raise err(422, "ไม่มีหมวดนี้")
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r)
        need_member(ctx)
        cur.execute(
            """INSERT INTO my_checklist (trip_id, user_id, category, label, custom, sort)
               SELECT %(t)s, %(u)s, %(c)s, %(l)s, true, COALESCE(max(sort), 0) + 1
               FROM my_checklist WHERE trip_id = %(t)s AND user_id = %(u)s
               RETURNING id, category, label, done, custom""",
            {"t": ctx.tid, "u": ctx.user["id"], "c": body.category, "l": body.label.strip()},
        )
        return cur.fetchone()


@t.patch("/mine/checklist/{iid}")
def tick_my_check(iid: int, body: MyCheckPatch, r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r)
        need_member(ctx)
        cur.execute("UPDATE my_checklist SET done = %s WHERE id = %s AND trip_id = %s AND user_id = %s",
                    (body.done, iid, ctx.tid, ctx.user["id"]))
        if not cur.rowcount:
            raise err(404, "ไม่มีรายการนี้")
    return {"ok": True}


@t.delete("/mine/checklist/{iid}")
def del_my_check(iid: int, r: TripReq = Depends()):
    """Only items the user added; the starter items stay (untick them instead)."""
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r)
        need_member(ctx)
        cur.execute("DELETE FROM my_checklist WHERE id = %s AND trip_id = %s AND user_id = %s AND custom",
                    (iid, ctx.tid, ctx.user["id"]))
        if not cur.rowcount:
            raise err(404, "ลบได้เฉพาะรายการที่เพิ่มเอง")
    return {"ok": True}


@t.post("/mine/checklist/clear")
def clear_my_checks(r: TripReq = Depends()):
    with pool.connection() as c, c.cursor() as cur:
        ctx = open_trip(cur, r)
        need_member(ctx)
        cur.execute("UPDATE my_checklist SET done = false WHERE trip_id = %s AND user_id = %s",
                    (ctx.tid, ctx.user["id"]))
    return {"ok": True}


app.include_router(t)


# ---------- static ----------

app.mount("/static", StaticFiles(directory=ROOT / "app" / "static"), name="static")
app.mount("/images", StaticFiles(directory=ROOT / "app" / "static" / "images"), name="images")


# The page is one file with all its JS: make browsers (and LINE's webview) check for a new version on every
# open instead of running a cached copy after a deploy. ETag keeps that check cheap (304 when unchanged).
PAGE_HEADERS = {"Cache-Control": "no-cache"}


@app.get("/")
def index():
    return FileResponse(ROOT / "app" / "static" / "index.html", headers=PAGE_HEADERS)


@app.get("/t/{code}")
def trip_page(code: str):
    return FileResponse(ROOT / "app" / "static" / "index.html", headers=PAGE_HEADERS)
