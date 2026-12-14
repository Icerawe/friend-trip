-- Runs on every app start (idempotent). The app creates the schema (DB_SCHEMA) and sets search_path
-- before running this file. The database is shared with other projects; the schema already isolates
-- this app, so table names carry no prefix (standard for every webapp project, see ~/.claude/skills/webapp-db).
--
-- Multi-trip: every group ("trip") has its own roles, players, polls and bill. Every row that belongs to
-- a trip carries trip_id, and every query filters on it. Sign-in is LINE (LIFF); see docs/spec/multi-trip.md.
-- Data from the single-room schema (before multi-trip) is copied in as trip 1 by scripts/migrate_multitrip.py.

-- ---------- people & sign-in ----------

-- One row per LINE account that has opened the app. line_user_id is per LINE provider ("Friend-Trip").
CREATE TABLE IF NOT EXISTS users (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  line_user_id text NOT NULL UNIQUE,
  display_name text NOT NULL,
  picture_url  text,
  created_at   timestamptz NOT NULL DEFAULT now(),
  last_seen_at timestamptz NOT NULL DEFAULT now()
);

-- Server session, made once from a verified LIFF ID token. The cookie holds the raw token; only its sha256 is stored.
CREATE TABLE IF NOT EXISTS sessions (
  token_hash bytea PRIMARY KEY,
  user_id    uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  expires_at timestamptz NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS sessions_user ON sessions (user_id);

-- Usage limits (how many trips a user may own, how many players their trips hold) come from the user's tier.
-- Tier names and their limits live in app/main.py (TIERS); see docs/spec/multi-trip.md. Everyone starts on 'default'.
ALTER TABLE users ADD COLUMN IF NOT EXISTS tier text NOT NULL DEFAULT 'default';

-- ---------- trips ----------

-- One group. Also the lock that serialises joins / role changes / poll transitions inside that trip.
CREATE TABLE IF NOT EXISTS trips (
  id          serial PRIMARY KEY,
  code        text NOT NULL UNIQUE,  -- invite code in the link /t/{code}
  name        text NOT NULL,
  -- Daily scores are drawn from -N + N/2 .. +N (N = score_range, integer division): skewed positive.
  score_range int  NOT NULL DEFAULT 5 CHECK (score_range BETWEEN 1 AND 20),
  -- 'random': draw every day. 'fixed': every role keeps roles.fixed_score (admin-editable, seeded from roles.json).
  score_mode  text NOT NULL DEFAULT 'random' CHECK (score_mode IN ('random', 'fixed')),
  bill_round  int  NOT NULL DEFAULT 1,  -- receipt files are grouped by it; was +1 per "ล้างบิล" (removed), so now stays 1
  created_by  uuid REFERENCES users(id) ON DELETE SET NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  archived_at timestamptz
);

-- "บริจาค" card in the bill tab (docs/spec/donate.md): one answer for the whole trip, from any member.
ALTER TABLE trips ADD COLUMN IF NOT EXISTS donation text CHECK (donation IN ('yes', 'later'));
ALTER TABLE trips ADD COLUMN IF NOT EXISTS donation_at timestamptz;

-- Who may run the trip. The creator is 'owner'; the owner can add 'admin's.
CREATE TABLE IF NOT EXISTS trip_admins (
  trip_id  int  NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
  user_id  uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  role     text NOT NULL DEFAULT 'admin' CHECK (role IN ('owner', 'admin')),
  added_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (trip_id, user_id)
);
CREATE INDEX IF NOT EXISTS trip_admins_user ON trip_admins (user_id);

-- ---------- roles & scores (per trip: each trip edits counts / on-off / fixed scores on its own) ----------

CREATE TABLE IF NOT EXISTS roles (
  trip_id     int  NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
  id          text NOT NULL,
  name_m      text NOT NULL,
  name_f      text NOT NULL,
  count       int  NOT NULL CHECK (count >= 0),
  enabled     boolean NOT NULL DEFAULT true,
  duty        text NOT NULL DEFAULT '',
  sort        int  NOT NULL DEFAULT 0,
  fixed_score int  CHECK (fixed_score BETWEEN -20 AND 20),
  PRIMARY KEY (trip_id, id)
);

-- One random score per role per day (Asia/Bangkok). Drawn once, server-side, so everyone sees the same numbers.
CREATE TABLE IF NOT EXISTS daily_scores (
  trip_id int  NOT NULL,
  day     date NOT NULL,
  role_id text NOT NULL,
  score   int  NOT NULL,
  PRIMARY KEY (trip_id, day, role_id),
  FOREIGN KEY (trip_id, role_id) REFERENCES roles (trip_id, id) ON DELETE CASCADE
);

-- ---------- players ----------

-- A player holds one role for as long as the admin doesn't reset roles; it carries across polls.
-- user_id links the player to a LINE account (NULL once that account is gone).
CREATE TABLE IF NOT EXISTS players (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  trip_id    int  NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
  user_id    uuid REFERENCES users(id) ON DELETE SET NULL,
  name       text NOT NULL,
  gender     char(1) NOT NULL CHECK (gender IN ('m', 'f')),
  role_id    text NOT NULL,
  flipped    boolean NOT NULL DEFAULT false,
  created_at timestamptz NOT NULL DEFAULT now(),
  UNIQUE (trip_id, name),
  UNIQUE (trip_id, id),
  FOREIGN KEY (trip_id, role_id) REFERENCES roles (trip_id, id)
);
CREATE UNIQUE INDEX IF NOT EXISTS players_one_per_user ON players (trip_id, user_id) WHERE user_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS players_user ON players (user_id);

-- ---------- polls ----------

-- One "เรื่อง" to vote on. draft -> open -> closed. At most one poll per trip is not closed.
CREATE TABLE IF NOT EXISTS polls (
  id           serial PRIMARY KEY,
  trip_id      int  NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
  title        text NOT NULL,
  status       text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'open', 'reveal', 'closed')),
  reveal_order int[]  NOT NULL DEFAULT '{}',  -- vote ids, shuffled once at reveal
  tie_seed     int    NOT NULL DEFAULT 0,     -- stored so everyone sees the same tie-break
  leftover     text[] NOT NULL DEFAULT '{}',  -- role slots nobody drew ("mystery cards")
  created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS polls_one_active ON polls (trip_id) WHERE status <> 'closed';
CREATE INDEX IF NOT EXISTS polls_trip ON polls (trip_id);

CREATE TABLE IF NOT EXISTS options (
  id         serial PRIMARY KEY,
  poll_id    int  NOT NULL REFERENCES polls(id) ON DELETE CASCADE,
  pos        int  NOT NULL,
  name       text NOT NULL,
  photo      bytea,
  photo_mime text,
  photo_rev  int  NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS options_poll ON options (poll_id);
-- option photos live in S3 (docs/spec/option-photos-s3.md); photo bytea is legacy until moved
ALTER TABLE options ADD COLUMN IF NOT EXISTS photo_key text;

-- Who the voter was and what their vote weighed is copied in at vote time, so old results survive a role reset
-- or a later score edit. role_id is that snapshot too, so it has no FK to roles.
CREATE TABLE IF NOT EXISTS votes (
  id          serial PRIMARY KEY,
  poll_id     int  NOT NULL REFERENCES polls(id) ON DELETE CASCADE,
  player_id   uuid REFERENCES players(id) ON DELETE SET NULL,
  option_id   int  NOT NULL REFERENCES options(id),
  weight      int  NOT NULL,
  role_id     text NOT NULL,
  player_name text NOT NULL,
  gender      char(1) NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (poll_id, player_id)
);

-- ---------- คิดเงิน (bill) — one per trip; the admin wipes it at the end like polls ----------
-- Money is stored in satang (int) so splits add up exactly.
-- Payer / sharers must be players of the same trip: enforced by the (trip_id, player) composite FKs.

CREATE TABLE IF NOT EXISTS expenses (
  id           serial PRIMARY KEY,
  trip_id      int  NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
  title        text NOT NULL,
  amount       int  NOT NULL CHECK (amount > 0),
  payer_id     uuid NOT NULL,
  split_mode   text NOT NULL CHECK (split_mode IN ('equal', 'custom')),
  note         text NOT NULL DEFAULT '',
  created_by   uuid REFERENCES players(id) ON DELETE SET NULL,
  receipt_key  text,  -- optional receipt photo in S3 (app/storage.py); the row only keeps the object key
  receipt_mime text,
  created_at   timestamptz NOT NULL DEFAULT now(),
  UNIQUE (trip_id, id),
  FOREIGN KEY (trip_id, payer_id) REFERENCES players (trip_id, id)
);
CREATE INDEX IF NOT EXISTS expenses_trip ON expenses (trip_id);

-- Every share is stored as a number, also for 'equal', so the summary is a plain SUM.
CREATE TABLE IF NOT EXISTS expense_shares (
  trip_id    int  NOT NULL,
  expense_id int  NOT NULL,
  player_id  uuid NOT NULL,
  share      int  NOT NULL CHECK (share >= 0),
  PRIMARY KEY (expense_id, player_id),
  FOREIGN KEY (trip_id, expense_id) REFERENCES expenses (trip_id, id) ON DELETE CASCADE,
  FOREIGN KEY (trip_id, player_id)  REFERENCES players (trip_id, id)
);

-- "ยืนยัน": the player checked the bill. Any change to the bill clears the trip's rows.
CREATE TABLE IF NOT EXISTS bill_confirms (
  trip_id      int  NOT NULL,
  player_id    uuid NOT NULL,
  confirmed_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (trip_id, player_id),
  FOREIGN KEY (trip_id, player_id) REFERENCES players (trip_id, id) ON DELETE CASCADE
);

-- "ได้รับแล้ว": one suggested transfer marked as paid. While any row exists the trip's bill can't be edited,
-- so the suggested transfers (and these amounts) stay the same.
CREATE TABLE IF NOT EXISTS bill_payments (
  trip_id int  NOT NULL,
  from_id uuid NOT NULL,
  to_id   uuid NOT NULL,
  amount  bigint NOT NULL,  -- satang; one transfer can sum many expenses, so int4 (max ~21.4M baht) is too small
  paid_by uuid REFERENCES players(id) ON DELETE SET NULL,
  paid_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (trip_id, from_id, to_id),
  FOREIGN KEY (trip_id, from_id) REFERENCES players (trip_id, id),
  FOREIGN KEY (trip_id, to_id)   REFERENCES players (trip_id, id)
);
-- existing databases: widen once (skip when already bigint, so startup takes no table lock)
DO $$ BEGIN
  IF (SELECT data_type FROM information_schema.columns
      WHERE table_schema = current_schema() AND table_name = 'bill_payments' AND column_name = 'amount') = 'integer' THEN
    ALTER TABLE bill_payments ALTER COLUMN amount TYPE bigint;
  END IF;
END $$;

-- ---------- เครื่องมือเที่ยว (trip tools) — private to one user inside one trip ----------
-- docs/spec/trip-tools.md. Phrase cards are fixed text in the page, so they have no table.
-- Keyed by (trip, user), not by player: leaving / re-joining the trip keeps them; deleting the trip drops them.

CREATE TABLE IF NOT EXISTS my_expenses (
  id         serial PRIMARY KEY,
  trip_id    int  NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
  user_id    uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  title      text NOT NULL,
  amount     numeric(16, 2) NOT NULL CHECK (amount > 0),  -- in `currency`
  currency   char(3) NOT NULL,
  rate       numeric(20, 10) NOT NULL CHECK (rate > 0),   -- baht per 1 unit of `currency`, as saved (1 for THB)
  thb        bigint NOT NULL CHECK (thb > 0),              -- satang = round(amount * rate * 100)
  category   text NOT NULL,
  spent_on   date NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS my_expenses_owner ON my_expenses (trip_id, user_id);
CREATE INDEX IF NOT EXISTS my_expenses_user_recent ON my_expenses (user_id, created_at DESC);

-- Packing list. The starter items are copied in the first time the user opens it (custom = false, not deletable).
CREATE TABLE IF NOT EXISTS my_checklist (
  id         serial PRIMARY KEY,
  trip_id    int  NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
  user_id    uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  category   text NOT NULL,
  label      text NOT NULL,
  done       boolean NOT NULL DEFAULT false,
  custom     boolean NOT NULL DEFAULT false,
  sort       int  NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS my_checklist_owner ON my_checklist (trip_id, user_id, sort);
