"""Copy the single-room data (old schema) into a multi-trip schema as one trip, then verify it.

    uv run python scripts/migrate_multitrip.py --target friendtrip_uat --target-bucket friend-trip-uat            # dry run
    uv run python scripts/migrate_multitrip.py --target friendtrip_uat --target-bucket friend-trip-uat --commit   # write
    ... --code abcd2345 --commit   # re-run: replaces that trip

- The source schema (default: friendtrip) is read through a READ ONLY session: it is never changed.
- The target schema gets app/schema.sql first (idempotent), so it can be new or already in use by other trips.
- Copy and verification run in one transaction on the target. Nothing is written unless --commit is given
  AND every check passes.
- Re-runnable: with --code of an earlier run, that trip is deleted in the target and copied again.
  Without --code a new invite code is generated and printed; pass it on the next run.
- Player ids (uuid) are kept, so votes / bill rows keep pointing at the same people. Serial ids (polls,
  options, votes, expenses) get new values in the target and every reference is remapped, including
  polls.reveal_order.
- Receipt files are COPIED from --source-bucket (default friend-trip) to --target-bucket under the trip's own
  key (receipts/trip=<code>/...), so the target app never points at, nor deletes, a file of the source.
  Copy happens only with --commit, after every DB check passed; sizes are checked before the DB commit.
  A dry run only checks that every source file exists.
- Copied players have no LINE account yet: each claims their name once with their old PIN.
  The owner is claimed once with the old ADMIN_KEY (POST /api/t/{code}/claim-admin).
See docs/spec/multi-trip.md.
"""

import argparse
import os
import posixpath
import secrets
import sys
from collections import Counter
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg
from dotenv import load_dotenv
from psycopg import sql
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row

ROOT = Path(__file__).resolve().parent.parent
CODE_ALPHABET = "23456789abcdefghjkmnpqrstuvwxyz"  # same as app/main.py
BKK = ZoneInfo("Asia/Bangkok")


def s3():
    import boto3
    from botocore.client import Config

    return boto3.client(
        "s3", endpoint_url=os.environ["S3_ENDPOINT_URL"], aws_access_key_id=os.environ["S3_ACCESS_KEY"],
        aws_secret_access_key=os.environ["S3_SECRET_KEY"], region_name=os.environ.get("S3_REGION", "ap-southeast-1"),
        config=Config(signature_version="s3v4"),
    )


def obj_size(c, bucket: str, key: str) -> int | None:
    try:
        return c.head_object(Bucket=bucket, Key=key)["ContentLength"]
    except Exception:
        return None


def new_receipt_key(code: str, bill_round: int, created_at, eid: int, old_key: str) -> str:
    """Same layout as receipt_key() in app/main.py; keeps the old file name."""
    dt = created_at.astimezone(BKK).strftime("%Y-%m-%d")
    return f"receipts/trip={code}/round={bill_round}/dt={dt}/expense={eid}/{posixpath.basename(old_key)}"


def connect(schema: str, readonly: bool) -> psycopg.Connection:
    c = psycopg.connect(
        make_conninfo(
            host=os.environ["DB_HOST"], port=os.environ.get("DB_PORT", "5432"), user=os.environ["DB_USER"],
            password=os.environ["DB_PASSWORD"], dbname=os.environ.get("DB_NAME", "postgres"),
            sslmode=os.environ.get("DB_SSLMODE", "require"),
        ),
        row_factory=dict_row, prepare_threshold=None,
    )
    if readonly:
        c.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
    c.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
    c.commit()
    return c


def has_table(c, schema: str, table: str) -> bool:
    return c.execute(
        "SELECT EXISTS (SELECT 1 FROM information_schema.tables WHERE table_schema = %s AND table_name = %s) AS x",
        (schema, table),
    ).fetchone()["x"]


def read_source(src) -> dict:
    q = lambda s: src.execute(s).fetchall()  # noqa: E731
    d = {
        "room": src.execute("SELECT * FROM room WHERE id = 1").fetchone(),
        "roles": q("SELECT * FROM roles ORDER BY sort, id"),
        "daily_scores": q("SELECT * FROM daily_scores ORDER BY day, role_id"),
        "players": q("SELECT * FROM players ORDER BY created_at, id"),
        "polls": q("SELECT * FROM polls ORDER BY id"),
        "options": q("SELECT * FROM options ORDER BY id"),
        "votes": q("SELECT * FROM votes ORDER BY id"),
        "expenses": q("SELECT * FROM expenses ORDER BY id"),
        "expense_shares": q("SELECT * FROM expense_shares ORDER BY expense_id, player_id"),
        "bill_confirms": q("SELECT * FROM bill_confirms ORDER BY player_id"),
        "bill_payments": q("SELECT * FROM bill_payments ORDER BY from_id, to_id"),
    }
    src.rollback()
    return d


def delete_trip(cur, tid: int) -> list[str]:
    """Same order as DELETE /api/t/{code}: rows with composite player FKs before players.
    Returns the trip's receipt keys (deleted from the target bucket after commit)."""
    cur.execute("SELECT receipt_key FROM expenses WHERE trip_id = %s AND receipt_key IS NOT NULL", (tid,))
    keys = [r["receipt_key"] for r in cur.fetchall()]
    for table in ("bill_payments", "bill_confirms", "expense_shares", "expenses", "polls"):
        cur.execute(sql.SQL("DELETE FROM {} WHERE trip_id = %s").format(sql.Identifier(table)), (tid,))
    cur.execute("DELETE FROM trips WHERE id = %s", (tid,))
    return keys


def copy(cur, d: dict, code: str, name: str) -> tuple[int, dict, list[tuple[str, str]]]:
    room = d["room"]
    cur.execute(
        """INSERT INTO trips (code, name, score_range, score_mode, bill_round)
           VALUES (%s, %s, %s, %s, %s) RETURNING id""",
        (code, name, room["score_range"], room["score_mode"], room["trip_id"]),
    )
    tid = cur.fetchone()["id"]
    for r in d["roles"]:
        cur.execute(
            """INSERT INTO roles (trip_id, id, name_m, name_f, count, enabled, duty, sort, fixed_score)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (tid, r["id"], r["name_m"], r["name_f"], r["count"], r["enabled"], r["duty"], r["sort"], r["fixed_score"]),
        )
    for s in d["daily_scores"]:
        cur.execute("INSERT INTO daily_scores (trip_id, day, role_id, score) VALUES (%s,%s,%s,%s)",
                    (tid, s["day"], s["role_id"], s["score"]))
    for p in d["players"]:
        cur.execute(
            """INSERT INTO players (id, trip_id, user_id, name, gender, role_id, flipped, pin, created_at)
               VALUES (%s,%s,NULL,%s,%s,%s,%s,%s,%s)""",
            (p["id"], tid, p["name"], p["gender"], p["role_id"], p["flipped"], p["pin"], p["created_at"]),
        )
    poll_map, opt_map, vote_map, exp_map, receipts = {}, {}, {}, {}, []
    for p in d["polls"]:
        cur.execute(
            """INSERT INTO polls (trip_id, title, status, tie_seed, leftover, created_at)
               VALUES (%s,%s,%s,%s,%s,%s) RETURNING id""",
            (tid, p["title"], p["status"], p["tie_seed"], p["leftover"], p["created_at"]),
        )
        poll_map[p["id"]] = cur.fetchone()["id"]
    for o in d["options"]:
        cur.execute(
            """INSERT INTO options (poll_id, pos, name, photo, photo_mime, photo_rev)
               VALUES (%s,%s,%s,%s,%s,%s) RETURNING id""",
            (poll_map[o["poll_id"]], o["pos"], o["name"], o["photo"], o["photo_mime"], o["photo_rev"]),
        )
        opt_map[o["id"]] = cur.fetchone()["id"]
    for v in d["votes"]:
        cur.execute(
            """INSERT INTO votes (poll_id, player_id, option_id, weight, role_id, player_name, gender, created_at)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
            (poll_map[v["poll_id"]], v["player_id"], opt_map[v["option_id"]], v["weight"], v["role_id"],
             v["player_name"], v["gender"], v["created_at"]),
        )
        vote_map[v["id"]] = cur.fetchone()["id"]
    for p in d["polls"]:  # reveal order holds vote ids: remap (a vote id missing in the source is dropped there too)
        cur.execute("UPDATE polls SET reveal_order = %s WHERE id = %s",
                    ([vote_map[i] for i in p["reveal_order"] if i in vote_map], poll_map[p["id"]]))
    for e in d["expenses"]:
        cur.execute(
            """INSERT INTO expenses (trip_id, title, amount, payer_id, split_mode, note, created_by,
                                     receipt_key, receipt_mime, created_at)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
            (tid, e["title"], e["amount"], e["payer_id"], e["split_mode"], e["note"], e["created_by"],
             None, e["receipt_mime"], e["created_at"]),
        )
        eid = exp_map[e["id"]] = cur.fetchone()["id"]
        if e["receipt_key"]:
            key = new_receipt_key(code, room["trip_id"], e["created_at"], eid, e["receipt_key"])
            cur.execute("UPDATE expenses SET receipt_key = %s WHERE id = %s", (key, eid))
            receipts.append((e["receipt_key"], key))
    for s in d["expense_shares"]:
        cur.execute("INSERT INTO expense_shares (trip_id, expense_id, player_id, share) VALUES (%s,%s,%s,%s)",
                    (tid, exp_map[s["expense_id"]], s["player_id"], s["share"]))
    for b in d["bill_confirms"]:
        cur.execute("INSERT INTO bill_confirms (trip_id, player_id, confirmed_at) VALUES (%s,%s,%s)",
                    (tid, b["player_id"], b["confirmed_at"]))
    for b in d["bill_payments"]:
        cur.execute(
            "INSERT INTO bill_payments (trip_id, from_id, to_id, amount, paid_by, paid_at) VALUES (%s,%s,%s,%s,%s,%s)",
            (tid, b["from_id"], b["to_id"], b["amount"], b["paid_by"], b["paid_at"]),
        )
    return tid, {"polls": poll_map, "options": opt_map, "votes": vote_map, "expenses": exp_map}, receipts


def verify(cur, d: dict, tid: int, maps: dict, code: str) -> list[tuple[str, object, object]]:
    """Every check returns (name, source value, target value). Compared as canonical, id-free values."""
    one = lambda q, *a: cur.execute(q, a).fetchall()  # noqa: E731
    pm, om, vm, em = maps["polls"], maps["options"], maps["votes"], maps["expenses"]
    out = []

    def check(name, a, b):
        out.append((name, a, b))

    room = d["room"]
    t = one("SELECT * FROM trips WHERE id = %s", tid)[0]
    check("trip settings", (room["score_range"], room["score_mode"], room["trip_id"]),
          (t["score_range"], t["score_mode"], t["bill_round"]))
    rk = ("id", "name_m", "name_f", "count", "enabled", "duty", "sort", "fixed_score")
    check("roles", sorted(tuple(r[k] for k in rk) for r in d["roles"]),
          sorted(tuple(r[k] for k in rk) for r in one("SELECT * FROM roles WHERE trip_id = %s", tid)))
    check("daily_scores", sorted((s["day"], s["role_id"], s["score"]) for s in d["daily_scores"]),
          sorted((s["day"], s["role_id"], s["score"]) for s in one("SELECT * FROM daily_scores WHERE trip_id = %s", tid)))
    pk = ("id", "name", "gender", "role_id", "flipped", "pin")
    check("players", sorted(tuple(str(p[k]) for k in pk) for p in d["players"]),
          sorted(tuple(str(p[k]) for k in pk) for p in one("SELECT * FROM players WHERE trip_id = %s", tid)))
    check("players linked to LINE (expect 0)", 0,
          one("SELECT count(*) AS n FROM players WHERE trip_id = %s AND user_id IS NOT NULL", tid)[0]["n"])

    tp = {p["id"]: p for p in one("SELECT * FROM polls WHERE trip_id = %s", tid)}
    check("polls", sorted((pm[p["id"]], p["title"], p["status"], p["tie_seed"], tuple(p["leftover"]),
                           tuple(vm[i] for i in p["reveal_order"] if i in vm)) for p in d["polls"]),
          sorted((p["id"], p["title"], p["status"], p["tie_seed"], tuple(p["leftover"]), tuple(p["reveal_order"]))
                 for p in tp.values()))
    to = one("SELECT o.* FROM options o JOIN polls p ON p.id = o.poll_id WHERE p.trip_id = %s", tid)
    check("options", sorted((om[o["id"]], pm[o["poll_id"]], o["pos"], o["name"], bytes(o["photo"] or b""),
                             o["photo_mime"]) for o in d["options"]),
          sorted((o["id"], o["poll_id"], o["pos"], o["name"], bytes(o["photo"] or b""), o["photo_mime"]) for o in to))
    tv = one("SELECT v.* FROM votes v JOIN polls p ON p.id = v.poll_id WHERE p.trip_id = %s", tid)
    vk = lambda v, poll, opt, vid: (vid, poll, str(v["player_id"]), opt, v["weight"], v["role_id"],  # noqa: E731
                                    v["player_name"], v["gender"])
    check("votes", sorted(vk(v, pm[v["poll_id"]], om[v["option_id"]], vm[v["id"]]) for v in d["votes"]),
          sorted(vk(v, v["poll_id"], v["option_id"], v["id"]) for v in tv))
    w = Counter()
    for v in d["votes"]:
        w[(pm[v["poll_id"]], om[v["option_id"]])] += v["weight"]
    wt = Counter()
    for v in tv:
        wt[(v["poll_id"], v["option_id"])] += v["weight"]
    check("vote weight per option", dict(w), dict(wt))

    te = one("SELECT * FROM expenses WHERE trip_id = %s", tid)
    ek = ("title", "amount", "split_mode", "note", "receipt_mime")
    check("expenses", sorted((em[e["id"]], str(e["payer_id"]), str(e["created_by"])) + tuple(e[k] for k in ek)
                             for e in d["expenses"]),
          sorted((e["id"], str(e["payer_id"]), str(e["created_by"])) + tuple(e[k] for k in ek) for e in te))
    check("receipts (expense -> own key)",
          sorted((em[e["id"]], new_receipt_key(code, room["trip_id"], e["created_at"], em[e["id"]], e["receipt_key"]))
                 for e in d["expenses"] if e["receipt_key"]),
          sorted((e["id"], e["receipt_key"]) for e in te if e["receipt_key"]))
    check("bill total (satang)", sum(e["amount"] for e in d["expenses"]), sum(e["amount"] for e in te))
    ts = one("SELECT * FROM expense_shares WHERE trip_id = %s", tid)
    check("expense_shares", sorted((em[s["expense_id"]], str(s["player_id"]), s["share"]) for s in d["expense_shares"]),
          sorted((s["expense_id"], str(s["player_id"]), s["share"]) for s in ts))

    def net(exps, shares):
        n = Counter()
        for e in exps:
            n[str(e["payer_id"])] += e["amount"]
        for s in shares:
            n[str(s["player_id"])] -= s["share"]
        return dict(n)

    check("net balance per player", net(d["expenses"], d["expense_shares"]), net(te, ts))
    check("bill_confirms", sorted(str(b["player_id"]) for b in d["bill_confirms"]),
          sorted(str(b["player_id"]) for b in one("SELECT * FROM bill_confirms WHERE trip_id = %s", tid)))
    bk = lambda b: (str(b["from_id"]), str(b["to_id"]), b["amount"], str(b["paid_by"]))  # noqa: E731
    check("bill_payments", sorted(bk(b) for b in d["bill_payments"]),
          sorted(bk(b) for b in one("SELECT * FROM bill_payments WHERE trip_id = %s", tid)))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--source", default="friendtrip", help="single-room schema to read (default: friendtrip)")
    ap.add_argument("--target", required=True, help="multi-trip schema to write, e.g. friendtrip_uat")
    ap.add_argument("--code", help="invite code of the trip; re-use the code of an earlier run to replace it")
    ap.add_argument("--name", default="ทริปป่วน", help="trip name (default: ทริปป่วน)")
    ap.add_argument("--source-bucket", default="friend-trip", help="bucket of the source receipts (default: friend-trip)")
    ap.add_argument("--target-bucket", help="bucket the target app uses (its S3_BUCKET); needed when there are receipts")
    ap.add_argument("--commit", action="store_true", help="write for real (default: dry run, rolled back)")
    a = ap.parse_args()
    load_dotenv(ROOT / ".env")

    if a.source == a.target:
        sys.exit("source and target must be different schemas")
    src, tgt = connect(a.source, readonly=True), connect(a.target, readonly=False)
    if not has_table(src, a.source, "room"):
        sys.exit(f"{a.source} has no single-room tables (room): nothing to migrate")
    if has_table(tgt, a.target, "room"):
        sys.exit(f"{a.target} holds single-room tables: target must be a multi-trip schema")

    d = read_source(src)
    code = (a.code or "".join(secrets.choice(CODE_ALPHABET) for _ in range(8))).lower()
    print(f"source {a.source}: " + ", ".join(f"{k} {len(v)}" for k, v in d.items() if isinstance(v, list)))

    tgt.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(a.target)))
    tgt.execute((ROOT / "app" / "schema.sql").read_text())
    with tgt.cursor() as cur:
        cur.execute("SELECT id FROM trips WHERE code = %s", (code,))
        old = cur.fetchone()
        if old:
            print(f"target {a.target}: trip {code} exists (id {old['id']}), replacing it")
        elif a.code:
            print(f"target {a.target}: no trip {code} yet, creating it")
        old_keys = delete_trip(cur, old["id"]) if old else []
        tid, maps, receipts = copy(cur, d, code, a.name)
        results = verify(cur, d, tid, maps, code)

    client = None
    if receipts:
        if not a.target_bucket:
            sys.exit(f"{len(receipts)} receipt file(s) to copy: pass --target-bucket (the target app's S3_BUCKET)")
        client = s3()
        src_sizes = {o: obj_size(client, a.source_bucket, o) for o, _ in receipts}
        results.append((f"receipt files in {a.source_bucket}", len(receipts),
                        sum(v is not None for v in src_sizes.values())))

    width = max(len(n) for n, _, _ in results)
    bad = 0
    for name, s, t in results:
        same = s == t
        bad += not same
        size = len(s) if isinstance(s, (list, dict)) else s
        print(f"  {'OK ' if same else 'BAD'} {name:<{width}}  {size if same else f'source {s!r} != target {t!r}'}")
    no_pin = [p["name"] for p in d["players"] if p["pin"] is None]
    if no_pin:
        print(f"  note: {len(no_pin)} player(s) without PIN can't claim their name: {', '.join(no_pin)}")

    if bad:
        tgt.rollback()
        print(f"\n{bad} check(s) failed: rolled back, nothing written")
        return 1
    if not a.commit:
        tgt.rollback()
        print(f"\nall checks passed. DRY RUN: rolled back. Write it with --commit --code {code}"
              + (f" ({len(receipts)} receipt file(s) will be copied)" if receipts else ""))
        return 0
    copied = []
    for o, n in receipts:  # after every DB check, before the DB commit
        body = client.get_object(Bucket=a.source_bucket, Key=o)
        client.put_object(Bucket=a.target_bucket, Key=n, Body=body["Body"].read(), ContentType=body["ContentType"])
        copied.append(n)
        if obj_size(client, a.target_bucket, n) != src_sizes[o]:
            tgt.rollback()
            for k in copied:
                client.delete_object(Bucket=a.target_bucket, Key=k)
            print(f"\nreceipt copy {o} -> {a.target_bucket}/{n}: size differs. Rolled back, copies removed")
            return 1
    if receipts:
        print(f"  OK  copied {len(receipts)} receipt file(s) {a.source_bucket} -> {a.target_bucket}")
    tgt.commit()
    # the replaced trip's files: only this trip's own keys in the target bucket, never anything else
    stale = [k for k in old_keys if k.startswith(f"receipts/trip={code}/") and k not in copied]
    if stale and a.target_bucket:
        client = client or s3()
        for k in stale:
            client.delete_object(Bucket=a.target_bucket, Key=k)
        print(f"  removed {len(stale)} receipt file(s) of the replaced trip from {a.target_bucket}")
    print(f"\nall checks passed. COMMITTED trip {code} (id {tid}) into {a.target}")
    print(f"  link: /t/{code}   owner: open it, admin tab, enter the old ADMIN_KEY")
    tb = f" --target-bucket {a.target_bucket}" if a.target_bucket else ""
    print(f"  re-run (replaces this trip): --target {a.target}{tb} --code {code} --commit")
    return 0


if __name__ == "__main__":
    sys.exit(main())
