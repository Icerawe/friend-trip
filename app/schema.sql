-- Runs on every app start (idempotent). The app creates the schema (DB_SCHEMA, default tripvote)
-- and sets search_path before running this file. Every table is prefixed tv_ because the
-- database is shared with other projects.

-- One-off: early versions created unprefixed tables in schema tripvote. Rename them, keeping data.
DO $$
DECLARE t text;
BEGIN
  FOREACH t IN ARRAY ARRAY['roles', 'room', 'players', 'polls', 'options', 'votes'] LOOP
    IF to_regclass('tripvote.' || t) IS NOT NULL AND to_regclass('tripvote.tv_' || t) IS NULL THEN
      EXECUTE format('ALTER TABLE tripvote.%I RENAME TO %I', t, 'tv_' || t);
    END IF;
  END LOOP;
  IF to_regclass('tripvote.polls_one_active') IS NOT NULL THEN
    ALTER INDEX tripvote.polls_one_active RENAME TO tv_polls_one_active;
  END IF;
  IF to_regclass('tripvote.options_poll') IS NOT NULL THEN
    ALTER INDEX tripvote.options_poll RENAME TO tv_options_poll;
  END IF;
END $$;

CREATE TABLE IF NOT EXISTS tv_roles (
  id       text PRIMARY KEY,
  name_m   text NOT NULL,
  name_f   text NOT NULL,
  count    int  NOT NULL CHECK (count >= 0),
  enabled  boolean NOT NULL DEFAULT true,
  duty     text NOT NULL DEFAULT '',
  sort     int  NOT NULL DEFAULT 0
);

-- Single settings row (id = 1). Also the lock that serialises joins / role changes.
CREATE TABLE IF NOT EXISTS tv_room (
  id     int PRIMARY KEY CHECK (id = 1)
);
INSERT INTO tv_room (id) VALUES (1) ON CONFLICT DO NOTHING;
-- Daily scores are drawn from -score_range .. +score_range (centred on 0).
ALTER TABLE tv_room ADD COLUMN IF NOT EXISTS score_range int NOT NULL DEFAULT 8 CHECK (score_range BETWEEN 1 AND 20);

-- One random score per role per day (Asia/Bangkok). Drawn once, server-side, so everyone sees the same numbers.
CREATE TABLE IF NOT EXISTS tv_daily_scores (
  day     date NOT NULL,
  role_id text NOT NULL REFERENCES tv_roles(id),
  score   int  NOT NULL,
  PRIMARY KEY (day, role_id)
);

-- A player holds one role for as long as the admin doesn't reset roles; it carries across polls.
CREATE TABLE IF NOT EXISTS tv_players (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  token      uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),  -- lives in the player's cookie
  name       text NOT NULL UNIQUE,
  gender     char(1) NOT NULL CHECK (gender IN ('m', 'f')),
  role_id    text NOT NULL REFERENCES tv_roles(id),
  flipped    boolean NOT NULL DEFAULT false,
  created_at timestamptz NOT NULL DEFAULT now()
);
-- PIN 0-99 the player sets on first join; needed to log back in by name.
-- Not hashed: with 100 possible values a hash adds nothing. Brute force is stopped by the lockout.
ALTER TABLE tv_players ADD COLUMN IF NOT EXISTS pin smallint CHECK (pin BETWEEN 0 AND 99);
ALTER TABLE tv_players ADD COLUMN IF NOT EXISTS pin_fails int NOT NULL DEFAULT 0;
ALTER TABLE tv_players ADD COLUMN IF NOT EXISTS pin_locked_until timestamptz;

-- One "เรื่อง" to vote on. draft -> open -> reveal -> closed. At most one poll is not closed.
CREATE TABLE IF NOT EXISTS tv_polls (
  id           serial PRIMARY KEY,
  title        text NOT NULL,
  status       text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'open', 'reveal', 'closed')),
  reveal_order int[]  NOT NULL DEFAULT '{}',  -- vote ids, shuffled once at reveal
  tie_seed     int    NOT NULL DEFAULT 0,     -- stored so everyone sees the same tie-break
  leftover     text[] NOT NULL DEFAULT '{}',  -- role slots nobody drew ("mystery cards")
  created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS tv_polls_one_active ON tv_polls ((true)) WHERE status <> 'closed';

CREATE TABLE IF NOT EXISTS tv_options (
  id         serial PRIMARY KEY,
  poll_id    int  NOT NULL REFERENCES tv_polls(id) ON DELETE CASCADE,
  pos        int  NOT NULL,
  name       text NOT NULL,
  photo      bytea,
  photo_mime text,
  photo_rev  int  NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS tv_options_poll ON tv_options (poll_id);

-- Who the voter was and what their vote weighed is copied in at vote time,
-- so old results survive a role reset or a later score edit.
CREATE TABLE IF NOT EXISTS tv_votes (
  id          serial PRIMARY KEY,
  poll_id     int  NOT NULL REFERENCES tv_polls(id) ON DELETE CASCADE,
  player_id   uuid REFERENCES tv_players(id) ON DELETE SET NULL,
  option_id   int  NOT NULL REFERENCES tv_options(id),
  weight      int  NOT NULL,
  role_id     text NOT NULL REFERENCES tv_roles(id),
  player_name text NOT NULL,
  gender      char(1) NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (poll_id, player_id)
);

-- Columns no longer used: fixed role score (replaced by tv_daily_scores), player-count target
-- (room capacity = role slots), step-by-step reveal counter.
ALTER TABLE tv_roles DROP COLUMN IF EXISTS score;
ALTER TABLE tv_room  DROP COLUMN IF EXISTS target;
ALTER TABLE tv_polls DROP COLUMN IF EXISTS shown;
