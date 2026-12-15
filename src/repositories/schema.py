"""DDL according to the ERD (docs/ERD.drawio). Runs in db.connect().

An added column does not get into an already existing database by itself - every
table here is only CREATE TABLE IF NOT EXISTS, so it does not reach the half-done
schema, and an INSERT into the new column then hits "table listings has no column
named ...".

A column that has the same value for all existing rows is enough to add by hand
once - for `country` it ran like this:

    ALTER TABLE listings ADD COLUMN country TEXT NOT NULL DEFAULT 'Czechia';

SQLite allows NOT NULL on an added column only with a default value - and that one
gets filled into the existing rows immediately, so no UPDATE is needed. The result
differs from a freshly created DB only decoratively: the column is only at the end
and carries that DEFAULT. Nothing speaks against it, the model and the scraper both
give `country` always.

Everything else (renaming, type, CHECK) cannot be done this way - delete
data/guessbnb.db and run the scraper again; README's command table has the delete-and-reseed line.
"""

SCHEMA = """
-- F6 (D-027): accounts are ours now. `password_hash` is one self-describing string --
-- pbkdf2_sha256$iterations$salt$hash -- so the cost parameter can rise without another migration, and
-- algorithm/salt/hash cannot disagree with each other the way two separate columns can. NULL means the
-- row cannot log in (a row written before F6, or one made outside /api/register).
-- `auth0_id` keeps its name and means the subject claim; ours is local:<username>. Renaming it would
-- cost the delete-and-rebuild path below for nothing but a nicer word.
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    auth0_id      TEXT    NOT NULL UNIQUE,
    username      TEXT    NOT NULL,
    password_hash TEXT,
    global_score  INTEGER NOT NULL DEFAULT 0 CHECK (global_score >= 0),
    created_at    TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE INDEX IF NOT EXISTS idx_users_score ON users (global_score DESC);

-- The username IS the credential now, so it has to be unique. NOCASE, because `You` and `you` must not
-- be two accounts and two leaderboard entries.
CREATE UNIQUE INDEX IF NOT EXISTS uq_users_username ON users (username COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS listings (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    external_id   TEXT    NOT NULL UNIQUE,
    city          TEXT    NOT NULL,
    country       TEXT    NOT NULL,
    neighbourhood TEXT,
    latitude      REAL             CHECK (latitude IS NULL OR (latitude >= -90 AND latitude <= 90)),
    longitude     REAL             CHECK (longitude IS NULL OR (longitude >= -180 AND longitude <= 180)),
    name          TEXT    NOT NULL,
    property_type TEXT    NOT NULL,
    room_type     TEXT    NOT NULL,
    accommodates  INTEGER NOT NULL CHECK (accommodates >= 1),
    bedrooms      INTEGER          CHECK (bedrooms >= 0),
    beds          INTEGER          CHECK (beds >= 0),
    bathrooms     REAL             CHECK (bathrooms >= 0),
    rating        REAL             CHECK (rating IS NULL OR (rating >= 0 AND rating <= 5)),
    reviews_count INTEGER NOT NULL DEFAULT 0 CHECK (reviews_count >= 0),
    price         REAL    NOT NULL CHECK (price > 0)
);

CREATE INDEX IF NOT EXISTS idx_listings_city ON listings (city);

CREATE TABLE IF NOT EXISTS photos (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    listing_id    INTEGER NOT NULL REFERENCES listings (id) ON DELETE CASCADE,
    image_url     TEXT    NOT NULL,
    display_order INTEGER NOT NULL CHECK (display_order >= 1)
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_photos_listing_order ON photos (listing_id, display_order);

-- F5. ONE table, not the two #L218 names — the amendment is dated on the roadmap card, argued in
-- devlog 2026-12-08 and recorded as D-025; the short version is that docs/ERD.drawio has three entities (users, listings,
-- photos) and neither game_result nor game_result_player is among them. What the assignment asks for is
-- "uloží výsledky přihlášených uživatelů ... a přepočítá jejich umístění v globálním žebříčku", which is
-- a row per scored player plus users.global_score, and nothing asks for a header row per game.
--
-- What the header row WAS buying is here instead, in the one place that needs it:
-- UNIQUE (room_code, game_no, user_id). It is the idempotency key #L223 demands ("repeated write of the
-- same game changes nothing"), and it is why the same account cannot appear twice in one game — which
-- matters because two seats CAN hold one account (two tabs, one token) and `record_game` folds them
-- before writing, so a row's score and the bump to users.global_score are the same number by
-- construction rather than by luck.
--
-- city and rounds are repeated per row rather than normalised away: ten rows a game, and they are the
-- only game-level facts anyone is likely to ask this table for.
CREATE TABLE IF NOT EXISTS game_result (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    room_code    TEXT    NOT NULL,
    game_no      INTEGER NOT NULL,
    user_id      INTEGER NOT NULL REFERENCES users (id) ON DELETE CASCADE,
    display_name TEXT    NOT NULL,
    score        INTEGER NOT NULL CHECK (score >= 0),
    city         TEXT,
    rounds       INTEGER,
    created_at   TEXT    NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE UNIQUE INDEX IF NOT EXISTS uq_game_result
    ON game_result (room_code, game_no, user_id);

-- The per-player history read ("this account's last ten games"). `created_at DESC` matches how
-- idx_users_score is spelled: descending because both are read from the top.
CREATE INDEX IF NOT EXISTS idx_game_result_user ON game_result (user_id, created_at DESC);
"""
