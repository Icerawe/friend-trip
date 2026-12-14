"""Move vote-option photos from options.photo (bytea) to S3. docs/spec/option-photos-s3.md

    uv run python -m scripts.move_option_photos            # dry run: count what would move
    uv run python -m scripts.move_option_photos --apply    # move them

Uses the same env as the app (.env or the shell): DB_* with DB_SCHEMA, and S3_*. One schema per run.
Safe to re-run: only rows that still have bytea and no photo_key are touched, one transaction per photo.
"""

import argparse
import os
import secrets
import sys

import psycopg
from psycopg import sql
from psycopg.rows import dict_row

from app import storage
from app.main import SCHEMA, conninfo


def move(c, apply: bool, ids: list[int] | None = None) -> tuple[int, int]:
    """Move legacy bytea photos (all, or only option `ids`). Returns (moved, failed)."""
    todo = c.execute(
        """SELECT o.id, o.poll_id, t.code, length(o.photo) AS size
           FROM options o JOIN polls p ON p.id = o.poll_id JOIN trips t ON t.id = p.trip_id
           WHERE o.photo IS NOT NULL AND o.photo_key IS NULL AND (%s::int[] IS NULL OR o.id = ANY(%s))
           ORDER BY o.id""",
        (ids, ids),
    ).fetchall()
    c.commit()
    total = sum(r["size"] for r in todo)
    print(f"schema {SCHEMA}, bucket {os.environ['S3_BUCKET']}: {len(todo)} photos, {total / 1024:.0f} KB to move")
    if not apply:
        print("dry run; add --apply to move them")
        return 0, 0

    # restore point: rolling the code back after this run needs the bytea (docs/spec/option-photos-s3.md)
    c.execute("CREATE TABLE IF NOT EXISTS options_photo_bak AS SELECT id, photo, photo_mime FROM options WHERE false")
    c.execute("""INSERT INTO options_photo_bak SELECT id, photo, photo_mime FROM options o
                 WHERE id = ANY(%s) AND photo IS NOT NULL
                   AND NOT EXISTS (SELECT 1 FROM options_photo_bak b WHERE b.id = o.id)""",
              ([r["id"] for r in todo],))
    c.commit()

    moved = failed = 0
    for r in todo:
        with c.transaction():
            row = c.execute(
                """SELECT photo, photo_mime, photo_key,
                          to_char(now() AT TIME ZONE 'Asia/Bangkok', 'YYYYMMDD-HH24MISS') AS ts
                   FROM options WHERE id = %s FOR UPDATE""",
                (r["id"],),
            ).fetchone()
            if not row or row["photo"] is None or row["photo_key"]:
                continue  # deleted or changed since the count
            mime = row["photo_mime"] or "image/jpeg"
            key = (f"photos/trip={r['code']}/poll={r['poll_id']}/option={r['id']}/"
                   f"{row['ts']}-{secrets.token_hex(3)}.{mime.split('/')[-1]}")
            try:
                storage.put(key, bytes(row["photo"]), mime)
            except Exception as e:
                failed += 1
                print(f"option {r['id']}: upload failed, kept in DB ({e})", file=sys.stderr)
                continue
            # photo_rev stays: the bytes are the same, so cached URLs are still right
            c.execute("UPDATE options SET photo_key = %s, photo = NULL, photo_mime = %s WHERE id = %s",
                      (key, mime, r["id"]))
            moved += 1
    print(f"moved {moved}, failed {failed}")
    return moved, failed


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="upload and clear the bytea (default: dry run)")
    args = ap.parse_args()
    if not storage.enabled():
        print("S3_BUCKET / S3_ENDPOINT_URL not set", file=sys.stderr)
        return 1
    env = SCHEMA.rsplit("_", 1)[-1]  # friendtrip_prod -> prod
    if not os.environ["S3_BUCKET"].endswith(f"-{env}"):
        print(f"bucket {os.environ['S3_BUCKET']} is not for schema {SCHEMA}: set both for the same env", file=sys.stderr)
        return 1
    with psycopg.connect(conninfo(), row_factory=dict_row, prepare_threshold=None) as c:
        c.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(SCHEMA)))
        _, failed = move(c, args.apply)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
