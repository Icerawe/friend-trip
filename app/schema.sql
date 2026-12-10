-- Runs on every app start (idempotent). The app creates the schema (DB_SCHEMA, default friendtrip)
-- and sets search_path before running this file. The database is shared with other projects;
-- the schema already isolates this app, so table names carry no prefix
-- (standard for every webapp project, see ~/.claude/skills/webapp-db).

CREATE TABLE IF NOT EXISTS roles (
  id       text PRIMARY KEY,
  name_m   text NOT NULL,
  name_f   text NOT NULL,
  count    int  NOT NULL CHECK (count >= 0),
  enabled  boolean NOT NULL DEFAULT true,
  duty     text NOT NULL DEFAULT '',
  sort     int  NOT NULL DEFAULT 0
);

-- Single settings row (id = 1). Also the lock that serialises joins / role changes.
CREATE TABLE IF NOT EXISTS room (
  id     int PRIMARY KEY CHECK (id = 1)
);
INSERT INTO room (id) VALUES (1) ON CONFLICT DO NOTHING;
-- Daily scores are drawn from -N + N/2 .. +N (N = score_range, integer division): skewed positive.
ALTER TABLE room ADD COLUMN IF NOT EXISTS score_range int NOT NULL DEFAULT 5 CHECK (score_range BETWEEN 1 AND 20);
ALTER TABLE room ALTER COLUMN score_range SET DEFAULT 5;
-- 'random': draw every day (above). 'fixed': every role keeps roles.fixed_score (admin-editable, seeded from roles.json).
ALTER TABLE room ADD COLUMN IF NOT EXISTS score_mode text NOT NULL DEFAULT 'random' CHECK (score_mode IN ('random', 'fixed'));
ALTER TABLE roles ADD COLUMN IF NOT EXISTS fixed_score int CHECK (fixed_score BETWEEN -20 AND 20);

-- One random score per role per day (Asia/Bangkok). Drawn once, server-side, so everyone sees the same numbers.
CREATE TABLE IF NOT EXISTS daily_scores (
  day     date NOT NULL,
  role_id text NOT NULL REFERENCES roles(id),
  score   int  NOT NULL,
  PRIMARY KEY (day, role_id)
);

-- A player holds one role for as long as the admin doesn't reset roles; it carries across polls.
CREATE TABLE IF NOT EXISTS players (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  token      uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),  -- lives in the player's cookie
  name       text NOT NULL UNIQUE,
  gender     char(1) NOT NULL CHECK (gender IN ('m', 'f')),
  role_id    text NOT NULL REFERENCES roles(id),
  flipped    boolean NOT NULL DEFAULT false,
  created_at timestamptz NOT NULL DEFAULT now()
);
-- PIN 0-99 the player sets on first join; needed to log back in by name.
-- Not hashed: with 100 possible values a hash adds nothing. Brute force is stopped by the lockout.
ALTER TABLE players ADD COLUMN IF NOT EXISTS pin smallint CHECK (pin BETWEEN 0 AND 99);
ALTER TABLE players ADD COLUMN IF NOT EXISTS pin_fails int NOT NULL DEFAULT 0;
ALTER TABLE players ADD COLUMN IF NOT EXISTS pin_locked_until timestamptz;

-- One "เรื่อง" to vote on. draft -> open -> reveal -> closed. At most one poll is not closed.
CREATE TABLE IF NOT EXISTS polls (
  id           serial PRIMARY KEY,
  title        text NOT NULL,
  status       text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'open', 'reveal', 'closed')),
  reveal_order int[]  NOT NULL DEFAULT '{}',  -- vote ids, shuffled once at reveal
  tie_seed     int    NOT NULL DEFAULT 0,     -- stored so everyone sees the same tie-break
  leftover     text[] NOT NULL DEFAULT '{}',  -- role slots nobody drew ("mystery cards")
  created_at   timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS polls_one_active ON polls ((true)) WHERE status <> 'closed';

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

-- Who the voter was and what their vote weighed is copied in at vote time,
-- so old results survive a role reset or a later score edit.
CREATE TABLE IF NOT EXISTS votes (
  id          serial PRIMARY KEY,
  poll_id     int  NOT NULL REFERENCES polls(id) ON DELETE CASCADE,
  player_id   uuid REFERENCES players(id) ON DELETE SET NULL,
  option_id   int  NOT NULL REFERENCES options(id),
  weight      int  NOT NULL,
  role_id     text NOT NULL REFERENCES roles(id),
  player_name text NOT NULL,
  gender      char(1) NOT NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  UNIQUE (poll_id, player_id)
);

-- Columns no longer used: fixed role score (replaced by daily_scores), player-count target
-- (room capacity = role slots), step-by-step reveal counter.
ALTER TABLE roles DROP COLUMN IF EXISTS score;
ALTER TABLE room  DROP COLUMN IF EXISTS target;
ALTER TABLE polls DROP COLUMN IF EXISTS shown;

-- ---------- คิดเงิน (bill) — one trip at a time; the admin wipes it at the end like polls ----------
-- Money is stored in satang (int) so splits add up exactly.
CREATE TABLE IF NOT EXISTS expenses (
  id         serial PRIMARY KEY,
  title      text NOT NULL,
  amount     int  NOT NULL CHECK (amount > 0),
  payer_id   uuid NOT NULL REFERENCES players(id),
  split_mode text NOT NULL CHECK (split_mode IN ('equal', 'custom')),
  note       text NOT NULL DEFAULT '',
  created_by uuid REFERENCES players(id) ON DELETE SET NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

-- Every share is stored as a number, also for 'equal', so the summary is a plain SUM.
-- trip number: +1 every time the admin clears the bill (end of trip); receipt files are grouped by it
ALTER TABLE room ADD COLUMN IF NOT EXISTS trip_id int NOT NULL DEFAULT 1;

-- optional receipt photo, stored in S3 (app/storage.py); the row only keeps the object key
ALTER TABLE expenses ADD COLUMN IF NOT EXISTS receipt_key  text;
ALTER TABLE expenses ADD COLUMN IF NOT EXISTS receipt_mime text;

CREATE TABLE IF NOT EXISTS expense_shares (
  expense_id int  NOT NULL REFERENCES expenses(id) ON DELETE CASCADE,
  player_id  uuid NOT NULL REFERENCES players(id),
  share      int  NOT NULL CHECK (share >= 0),
  PRIMARY KEY (expense_id, player_id)
);

-- "ยืนยัน": the player checked the bill. Any change to the bill clears every row.
CREATE TABLE IF NOT EXISTS bill_confirms (
  player_id    uuid PRIMARY KEY REFERENCES players(id) ON DELETE CASCADE,
  confirmed_at timestamptz NOT NULL DEFAULT now()
);

-- "จ่ายแล้ว": one suggested transfer marked as paid. While any row exists the bill can't be edited,
-- so the suggested transfers (and these amounts) stay the same.
CREATE TABLE IF NOT EXISTS bill_payments (
  from_id uuid NOT NULL REFERENCES players(id),
  to_id   uuid NOT NULL REFERENCES players(id),
  amount  int  NOT NULL,
  paid_by uuid REFERENCES players(id) ON DELETE SET NULL,
  paid_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (from_id, to_id)
);
