"""SQLite persistence layer.

Design:
- We keep EVERYTHING. Three tables:
    matches              one row per finalized match
    match_player_stats   one row per player per match
    raw_events           one row per envelope, full payload JSON
                         (lets us reprocess captures later when we add metrics)

- `raw_events.match_id` is the same id used in `matches.id` for events that
  fell inside a finalized match. For events outside any match (between matches,
  before MatchCreated, etc.) it's NULL.
- We don't store binary blobs - everything is text JSON. Disk is cheap and it
  makes inspection trivial (just `sqlite3 chumstats.db` and read).
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Iterable

from .session import MatchSummary, AGGREGATOR_VERSION

SCHEMA = """
CREATE TABLE IF NOT EXISTS matches (
    id              TEXT PRIMARY KEY,            -- MatchGuid or local-<uuid>
    started_at      REAL NOT NULL,               -- unix seconds
    ended_at        REAL NOT NULL,
    arena           TEXT NOT NULL,
    team0_score     INTEGER NOT NULL,
    team1_score     INTEGER NOT NULL,
    team0_name      TEXT NOT NULL DEFAULT 'Blue',
    team1_name      TEXT NOT NULL DEFAULT 'Orange',
    team0_color     TEXT NOT NULL DEFAULT '',
    team1_color     TEXT NOT NULL DEFAULT '',
    winner_team_num INTEGER NOT NULL,
    is_online       INTEGER NOT NULL,            -- 0/1
    crossbar_hits   INTEGER NOT NULL DEFAULT 0,
    regulation_seconds REAL NOT NULL DEFAULT 0,  -- in-game-clock length (no OT); survives the tick prune
    overtime_seconds   REAL NOT NULL DEFAULT 0,  -- OT elapsed on the game clock (0 if none)
    parser_version  INTEGER NOT NULL DEFAULT 0   -- aggregation logic version that produced this row
);

CREATE INDEX IF NOT EXISTS idx_matches_started ON matches(started_at);

CREATE TABLE IF NOT EXISTS match_player_stats (
    match_id    TEXT NOT NULL,
    primary_id  TEXT NOT NULL,                   -- e.g. "Steam|76561...|0"; bots: "Unknown|0|<name>" (bot_row_id)
    name        TEXT NOT NULL,
    team_num    INTEGER NOT NULL,
    goals       INTEGER NOT NULL DEFAULT 0,
    shots       INTEGER NOT NULL DEFAULT 0,
    assists     INTEGER NOT NULL DEFAULT 0,
    saves       INTEGER NOT NULL DEFAULT 0,
    demos       INTEGER NOT NULL DEFAULT 0,
    touches     INTEGER NOT NULL DEFAULT 0,
    score       INTEGER NOT NULL DEFAULT 0,
    is_bot      INTEGER NOT NULL DEFAULT 0,
    is_mvp      INTEGER NOT NULL DEFAULT 0,
    platform    TEXT NOT NULL DEFAULT 'Unknown',

    -- Derived from tick state.
    ticks_total       INTEGER NOT NULL DEFAULT 0,
    ticks_on_wall     INTEGER NOT NULL DEFAULT 0,
    ticks_on_ground   INTEGER NOT NULL DEFAULT 0,
    ticks_in_air      INTEGER NOT NULL DEFAULT 0,
    ticks_boosting    INTEGER NOT NULL DEFAULT 0,
    ticks_supersonic  INTEGER NOT NULL DEFAULT 0,
    ticks_zero_boost  INTEGER NOT NULL DEFAULT 0,
    ticks_full_boost  INTEGER NOT NULL DEFAULT 0,
    speed_sum         REAL    NOT NULL DEFAULT 0,
    speed_max         REAL    NOT NULL DEFAULT 0,
    boost_used        REAL    NOT NULL DEFAULT 0,

    PRIMARY KEY (match_id, primary_id, team_num),
    FOREIGN KEY (match_id) REFERENCES matches(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_mps_primary ON match_player_stats(primary_id);

CREATE TABLE IF NOT EXISTS match_habits (      -- private page: one row per match
    match_id    TEXT PRIMARY KEY,
    primary_id  TEXT NOT NULL,
    data        TEXT NOT NULL                    -- habits.match_habits() JSON
);

CREATE TABLE IF NOT EXISTS uploads (           -- recorder: matches the site has answered for
    match_id TEXT PRIMARY KEY,
    at       REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS raw_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    received_at REAL NOT NULL,
    match_id    TEXT,
    event       TEXT NOT NULL,
    payload     TEXT NOT NULL                    -- raw inner JSON string
);

CREATE TABLE IF NOT EXISTS match_extras (
    match_id        TEXT PRIMARY KEY,
    duration_seconds REAL NOT NULL DEFAULT 0,
    ball_touches    TEXT NOT NULL DEFAULT '[]',  -- JSON array of BallTouch dicts
    goal_events     TEXT NOT NULL DEFAULT '[]',  -- JSON array of goal records
    FOREIGN KEY (match_id) REFERENCES matches(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_raw_match ON raw_events(match_id);
CREATE INDEX IF NOT EXISTS idx_raw_event ON raw_events(event);

-- Multi-user sync: one row per friend authorized to upload to this server.
-- Only meaningful on the central server; harmless on clients.
CREATE TABLE IF NOT EXISTS users (
    user_id      TEXT PRIMARY KEY,           -- UUIDv4
    discord_id   TEXT UNIQUE,
    primary_id   TEXT UNIQUE NOT NULL,       -- Steam|... or Epic|... — locks identity
    display_name TEXT NOT NULL,
    api_key      TEXT UNIQUE NOT NULL,
    created_at   REAL NOT NULL               -- unix seconds
);

CREATE INDEX IF NOT EXISTS idx_users_api_key ON users(api_key);
CREATE INDEX IF NOT EXISTS idx_users_primary ON users(primary_id);

-- Server-wide key/value settings (admin-controlled). `stats_since` = unix
-- seconds; when set, every read sees only matches started at/after it.
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

BOT_ID = "Unknown|0|0"   # the game gives every bot this same id


def bot_row_id(primary_id: str, name: str) -> str:
    """The id a row is stored under. Bots share one id in the game's feed, so two
    bots on a team used to land on one row; their name tells them apart."""
    return f"Unknown|0|{name}" if primary_id == BOT_ID else primary_id


def _bot_mvp(bots, winner: int):
    """(primary_id, name) of the one bot that is MVP. The feed's shared id flags
    every bot at once; the game's rule is the top score on the winning team.
    `bots` = (primary_id, name, team_num, score) of the flagged bots."""
    won = [b for b in bots if b[2] == winner]
    return max(won, key=lambda b: b[3] or 0)[:2] if won else None


# Manual identity merges: the same person playing on more than one account.
# Keyed by the alias account's primary_id -> the canonical (name, primary_id) it
# folds into. Applied to existing rows on startup AND to incoming uploads, so the
# merge is durable across re-uploads.
PLAYER_ALIASES: dict[str, tuple[str, str]] = {
    # vexxlol (Steam) is the same person as vexxloll (Epic) — "Vex".
    "Steam|76561197972356941|0": ("vexxloll", "Epic|c20c9f350bf84db98acb992ffe6e137c|0"),
}


class UploadConflict(ValueError):
    """An upload disagrees with the result already stored for that match."""


class Store:
    def __init__(self, db_path: str | Path, repair: bool = True):
        """repair=False skips the repairs that read every raw event. The gaming PC
        keeps 30 ticks a second (12 GB), so there they take minutes; the site's
        own DB has no ticks and runs them at each start."""
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._conn(scoped=False) as c:
            c.executescript(SCHEMA)
            self._migrate(c)
            self._apply_player_aliases(c)
            if repair:
                self.apply_raw_name_aliases(c)
                self.derive_missing_mvps(c)
            self.backfill_air_ticks(c)

    @staticmethod
    def derive_missing_mvps(c, match_id: str | None = None) -> int:
        """Fill in an MVP for matches where the feed sent none.

        Rocket League gives MVP to the highest-scoring player on the winning
        team; when the Stats API leaves every is_mvp false (seen on forfeits),
        apply that rule and flag the row mvp_derived=1 so pages can say so. If
        a real MVP later arrives (another uploader's rows), the derived one is
        withdrawn. Idempotent; never deletes rows. Returns rows changed."""
        where, args = ("WHERE m.id = ?", [match_id]) if match_id else ("", [])
        changed = 0
        matches = c.execute(
            f"SELECT m.id, m.winner_team_num FROM matches m {where}", args).fetchall()
        for mrow in matches:
            mid, win = mrow[0], mrow[1]
            prow = c.execute(
                "SELECT primary_id, team_num, score, goals, name, is_mvp, mvp_derived "
                "FROM match_player_stats WHERE match_id = ?", (mid,)).fetchall()
            real = [r for r in prow if r[5] and not r[6]]
            derived = [r for r in prow if r[6]]
            if real:
                if derived:
                    changed += c.execute(
                        "UPDATE match_player_stats SET is_mvp = 0, mvp_derived = 0 "
                        "WHERE match_id = ? AND mvp_derived = 1", (mid,)).rowcount
                continue
            team = [r for r in prow if r[1] == win]
            if win not in (0, 1) or not team:
                continue
            top = sorted(team, key=lambda r: (-(r[2] or 0), -(r[3] or 0), r[4] or ""))[0]
            # If the stat feed announced the MVP by name (StatfeedEvent "MVP")
            # but the scoreboard flag never came, trust the announcement.
            for (pl,) in c.execute(
                    "SELECT payload FROM raw_events WHERE match_id = ? AND event = 'StatfeedEvent' "
                    "AND payload LIKE '%\"EventName\":\"MVP\"%'", (mid,)):
                try:
                    nm = (json.loads(pl).get("MainTarget") or {}).get("Name")
                except Exception:
                    nm = None
                hit = [r for r in team if nm and r[4] == nm]
                if hit:
                    top = hit[0]
                    break
            if len(derived) == 1 and derived[0][0] == top[0] and derived[0][1] == top[1]:
                continue
            c.execute("UPDATE match_player_stats SET is_mvp = 0, mvp_derived = 0 "
                      "WHERE match_id = ? AND mvp_derived = 1", (mid,))
            changed += c.execute(
                "UPDATE match_player_stats SET is_mvp = 1, mvp_derived = 1 "
                "WHERE match_id = ? AND primary_id = ? AND team_num = ?",
                (mid, top[0], top[1])).rowcount
        return changed

    def _apply_player_aliases(self, c) -> None:
        """Manual identity merges — same person on different accounts (see
        PLAYER_ALIASES). Idempotent: once merged, no rows match the alias
        primary_id so re-running no-ops. UPDATE OR IGNORE + DELETE folds an alias
        row into its canonical even if a canonical row already exists for a match."""
        for alias_pid, (cname, cpid) in PLAYER_ALIASES.items():
            c.execute("UPDATE OR IGNORE match_player_stats SET name = ?, primary_id = ? "
                      "WHERE primary_id = ?", (cname, cpid, alias_pid))
            c.execute("DELETE FROM match_player_stats WHERE primary_id = ?", (alias_pid,))

    @staticmethod
    def apply_raw_name_aliases(c, match_id: str | None = None) -> int:
        """Rename an alias account's in-game name inside raw_events payloads.

        _apply_player_aliases folds the scoreboard rows (match_player_stats) into
        the canonical identity, but every raw-event stat (demos given/taken, goal
        speed, hardest hit, posts, highlights, touch/goal/shot maps) is joined by
        NAME, and the raw payloads still carry the alias name. Measured 11/13:
        Vex's Steam name "vexxlol" vs canonical "vexxloll" left all of those at 0
        for him. The alias name comes from the PlayerJoined event, which carries
        the account's PrimaryId. Only matches where the canonical id sits on the
        roster are touched; exact JSON tokens only. Idempotent. Returns rows changed."""
        changed = 0
        for alias_pid, (cname, cpid) in PLAYER_ALIASES.items():
            names = {r[0] for r in c.execute(
                "SELECT DISTINCT json_extract(payload, '$.PlayerName') FROM raw_events "
                "WHERE event = 'PlayerJoined' AND json_extract(payload, '$.PrimaryId') = ?",
                (alias_pid,))}
            names.discard(None)
            names.discard(cname)
            scope = "SELECT match_id FROM match_player_stats WHERE primary_id = ?"
            args: list = [cpid]
            if match_id is not None:
                scope += " AND match_id = ?"
                args.append(match_id)
            for an in names:
                for key in ("Name", "PlayerName"):
                    old = json.dumps({key: an}, separators=(",", ":"))[1:-1]
                    new = json.dumps({key: cname}, separators=(",", ":"))[1:-1]
                    changed += c.execute(
                        f"UPDATE raw_events SET payload = REPLACE(payload, ?, ?) "
                        f"WHERE instr(payload, ?) > 0 AND match_id IN ({scope})",
                        [old, new, old, *args]).rowcount
        return changed

    @staticmethod
    def backfill_air_ticks(c, match_id: str | None = None) -> int:
        """Fill ticks_in_air for rows the old client stored as 0.

        The Stats API omits a boolean when it is false, so the old client never
        saw bOnGround=false/bOnWall=false and counted no air at all. On the
        wire a wall contact is also bOnGround=true (measured on a June capture:
        air ticks = ticks - bOnGround ticks exactly), so with the stored split
        (wall first, then ground) air = total - ground - wall. Idempotent."""
        where = ("WHERE ticks_in_air = 0 AND ticks_total > 0 AND ticks_on_ground > 0 "
                 "AND ticks_total > ticks_on_ground + ticks_on_wall")
        args: list = []
        if match_id is not None:
            where += " AND match_id = ?"
            args.append(match_id)
        return c.execute(
            "UPDATE match_player_stats SET ticks_in_air = "
            f"ticks_total - ticks_on_ground - ticks_on_wall {where}", args).rowcount

    def _migrate(self, c) -> None:
        """Additive, idempotent migrations for DBs created before a column
        existed. SQLite has no ADD COLUMN IF NOT EXISTS, so we check first."""
        cols = {r[1] for r in c.execute("PRAGMA table_info(matches)")}
        if "parser_version" not in cols:
            c.execute(
                "ALTER TABLE matches ADD COLUMN parser_version INTEGER NOT NULL DEFAULT 0"
            )
        if "regulation_seconds" not in cols:
            c.execute(
                "ALTER TABLE matches ADD COLUMN regulation_seconds REAL NOT NULL DEFAULT 0"
            )
        if "overtime_seconds" not in cols:
            c.execute(
                "ALTER TABLE matches ADD COLUMN overtime_seconds REAL NOT NULL DEFAULT 0"
            )

        if "playlist_id" not in {r[1] for r in c.execute("PRAGMA table_info(matches)")}:
            # NULL = the feed did not send Game.PlaylistId (older game or client).
            c.execute("ALTER TABLE matches ADD COLUMN playlist_id INTEGER")
        mps_cols = {r[1] for r in c.execute("PRAGMA table_info(match_player_stats)")}
        if "mvp_derived" not in mps_cols:
            # 1 = MVP filled in by us because the feed sent none (see
            # derive_missing_mvps); 0 = the game's own MVP flag (or not MVP).
            c.execute("ALTER TABLE match_player_stats ADD COLUMN "
                      "mvp_derived INTEGER NOT NULL DEFAULT 0")

        # Identity PK migration: re-key match_player_stats on
        # (match_id, primary_id, team_num). The old (match_id, name, team_num) PK
        # collapsed two different players who shared a name in one match (and an
        # INSERT OR IGNORE could then silently drop a row / roll back an upload).
        # Drift-proof: rebuild from the live table DDL, swapping only the PK
        # clause, so we copy whatever columns currently exist. Idempotent.
        mps_pk = {r[1] for r in c.execute("PRAGMA table_info(match_player_stats)") if r[5] > 0}
        if "name" in mps_pk and "primary_id" not in mps_pk:
            row = c.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='match_player_stats'"
            ).fetchone()
            new_sql = (row[0] if row else "").replace(
                "PRIMARY KEY (match_id, name, team_num)",
                "PRIMARY KEY (match_id, primary_id, team_num)",
            )
            # Only proceed if the PK clause was actually swapped (don't build a
            # table with the wrong/old key from an unexpected DDL).
            if "PRIMARY KEY (match_id, primary_id, team_num)" in new_sql:
                new_sql = new_sql.replace("match_player_stats", "match_player_stats_new", 1)
                c.execute(new_sql)
                # OR IGNORE: if a pre-rename name dupe produced two rows that now
                # share (match_id, primary_id, team_num), keep the first.
                c.execute("INSERT OR IGNORE INTO match_player_stats_new "
                          "SELECT * FROM match_player_stats")
                c.execute("DROP TABLE match_player_stats")
                c.execute("ALTER TABLE match_player_stats_new RENAME TO match_player_stats")
                c.execute("CREATE INDEX IF NOT EXISTS idx_mps_primary "
                          "ON match_player_stats(primary_id)")
        c.execute("UPDATE OR IGNORE match_player_stats SET primary_id = 'Unknown|0|' || name "
                  "WHERE primary_id = ? AND name NOT IN ('', '0')", (BOT_ID,))

    _only: tuple | None = None

    def narrowed(self, match_ids) -> "Store":
        """A read-only copy whose scoped reads see only these matches."""
        import copy
        st = copy.copy(self)
        st._only = tuple(match_ids)
        return st

    @contextmanager
    def _conn(self, scoped: bool = True):
        """Open a connection. `scoped` (the default, used by every read path)
        applies the admin `stats_since` cutoff: TEMP views named `matches`,
        `match_player_stats` and `match_extras` shadow the real tables (SQLite
        resolves unqualified names temp-first), so every existing query sees only
        matches from the cutoff on without being rewritten. Writes, dedup and
        maintenance pass scoped=False and see the full archive — nothing is ever
        deleted by the cutoff."""
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        try:
            con.execute("PRAGMA journal_mode=WAL")
            con.execute("PRAGMA synchronous=NORMAL")
            con.execute("PRAGMA foreign_keys=ON")
            if scoped:
                since = self._stats_since(con)
                if since is not None or self._only is not None:
                    self._apply_stats_scope(con, since, self._only)
            yield con
            con.commit()
        finally:
            con.close()

    @staticmethod
    def _stats_since(con) -> float | None:
        try:
            row = con.execute("SELECT value FROM settings WHERE key = 'stats_since'").fetchone()
        except sqlite3.OperationalError:  # pre-migration DB, no settings table yet
            return None
        try:
            return float(row[0]) if row and row[0] not in ("", None) else None
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _apply_stats_scope(con, since: float | None, only: tuple | None = None) -> None:
        if only is not None:  # already picked from the scoped matches
            # As text, not a temp table: some blocks open a connection per match
            # and never read these views.
            ids = "SELECT value FROM json_each('{}')".format(
                json.dumps(only).replace("'", "''"))
        else:
            # numeric literal; views can't take bound params
            ids = f"SELECT id FROM main.matches WHERE started_at >= {float(since)!r}"
        for table, col in (("matches", "id"), ("match_player_stats", "match_id"),
                           ("match_extras", "match_id")):
            con.execute(f"CREATE TEMP VIEW {table} AS "
                        f"SELECT * FROM main.{table} WHERE {col} IN ({ids})")

    # --- settings -----------------------------------------------------------

    def get_stats_since(self) -> float | None:
        with self._conn(scoped=False) as c:
            return self._stats_since(c)

    def set_stats_since(self, ts: float | None) -> None:
        """None = all time (clears the cutoff)."""
        with self._conn(scoped=False) as c:
            if ts is None:
                c.execute("DELETE FROM settings WHERE key = 'stats_since'")
            else:
                c.execute("INSERT INTO settings (key, value) VALUES ('stats_since', ?) "
                          "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                          (repr(float(ts)),))

    # --- writes -------------------------------------------------------------

    def save_match(self, s: MatchSummary) -> None:
        bot_mvp = _bot_mvp([(p.primary_id, p.name, p.team_num, p.score) for p in s.players
                            if p.is_bot and s.is_mvp.get(p.primary_id)], s.winner_team_num)
        with self._conn(scoped=False) as c:
            c.execute(
                """
                INSERT OR REPLACE INTO matches
                (id, started_at, ended_at, arena, team0_score, team1_score,
                 team0_name, team1_name, team0_color, team1_color,
                 winner_team_num, is_online, crossbar_hits,
                 regulation_seconds, overtime_seconds, parser_version, playlist_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    s.match_id, s.started_at, s.ended_at, s.arena,
                    s.team0_score, s.team1_score,
                    s.team0_name, s.team1_name,
                    s.color_primary.get(0, ""), s.color_primary.get(1, ""),
                    s.winner_team_num,
                    1 if s.is_online else 0, s.crossbar_hits,
                    s.regulation_seconds, s.overtime_seconds, AGGREGATOR_VERSION,
                    s.playlist_id,
                ),
            )
            c.execute("DELETE FROM match_player_stats WHERE match_id = ?", (s.match_id,))
            c.executemany(
                """
                INSERT OR IGNORE INTO match_player_stats
                (match_id, primary_id, name, team_num, goals, shots, assists, saves,
                 demos, touches, score, is_bot, is_mvp, platform,
                 ticks_total, ticks_on_wall, ticks_on_ground, ticks_in_air,
                 ticks_boosting, ticks_supersonic, ticks_zero_boost, ticks_full_boost,
                 speed_sum, speed_max, boost_used)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                        ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        s.match_id, bot_row_id(p.primary_id, p.name), p.name, p.team_num,
                        p.goals, p.shots, p.assists, p.saves, p.demos, p.touches, p.score,
                        1 if p.is_bot else 0,
                        1 if (bot_mvp == (p.primary_id, p.name) if p.is_bot
                              else s.is_mvp.get(p.primary_id)) else 0,
                        p.platform,
                        p.ticks_total, p.ticks_on_wall, p.ticks_on_ground, p.ticks_in_air,
                        p.ticks_boosting, p.ticks_supersonic, p.ticks_zero_boost, p.ticks_full_boost,
                        p.speed_sum, p.speed_max, p.boost_used,
                    )
                    for p in s.players
                ],
            )
            from dataclasses import asdict
            c.execute(
                """
                INSERT OR REPLACE INTO match_extras
                (match_id, duration_seconds, ball_touches, goal_events)
                VALUES (?, ?, ?, ?)
                """,
                (
                    s.match_id,
                    s.duration_seconds,
                    json.dumps([asdict(b) for b in s.ball_touches]),
                    json.dumps(s.goal_events),
                ),
            )
            self.derive_missing_mvps(c, s.match_id)

    def has_match(self, match_id: str) -> bool:
        with self._conn(scoped=False) as c:
            return c.execute(
                "SELECT 1 FROM matches WHERE id = ? LIMIT 1", (match_id,)
            ).fetchone() is not None

    def mark_uploaded(self, match_id: str) -> None:
        with self._conn(scoped=False) as c:
            c.execute("INSERT OR REPLACE INTO uploads VALUES (?, strftime('%s','now'))", (match_id,))

    def not_uploaded(self, primary_id: str, since_ts: float) -> list[str]:
        """His finished matches since then that the site never answered for, oldest first."""
        with self._conn(scoped=False) as c:
            return [r[0] for r in c.execute(
                "SELECT m.id FROM matches m JOIN match_player_stats s ON s.match_id = m.id"
                " WHERE s.primary_id = ? AND m.started_at >= ? AND m.winner_team_num IN (0, 1)"
                " AND m.id NOT IN (SELECT match_id FROM uploads) ORDER BY m.started_at",
                (primary_id, since_ts))]

    def save_habits(self, match_id: str, primary_id: str, data: str) -> None:
        with self._conn() as c:
            c.execute("INSERT OR REPLACE INTO match_habits VALUES (?,?,?)",
                      (match_id, primary_id, data))

    def fix_boost(self, match_id: str, fix: dict) -> None:
        """Correct a stored match from its original ticks: near-empty time and
        boost used per teammate, and the playlist. Scores are never touched.
        fix = {"players": {primary_id: [near-empty share 0-1, boost used]}, "playlist_id": n}"""
        with self._conn(scoped=False) as c:
            for pid, (low, used) in fix["players"].items():
                low, used = float(low), float(used)
                if not (0 <= low <= 1 and 0 <= used < 100_000):
                    raise ValueError("out of range")
                pid = PLAYER_ALIASES[pid][1] if pid in PLAYER_ALIASES else pid
                c.execute("UPDATE match_player_stats SET ticks_zero_boost = round(? * ticks_total),"
                          " boost_used = ? WHERE match_id = ? AND primary_id = ? AND ticks_total > 0",
                          (low, used, match_id, pid))
            c.execute("UPDATE matches SET parser_version = max(parser_version, ?),"
                      " playlist_id = coalesce(playlist_id, ?) WHERE id = ?",
                      (AGGREGATOR_VERSION, fix.get("playlist_id"), match_id))

    def list_habits(self, primary_id: str) -> list[dict]:
        """Newest first, with the result and his score."""
        with self._conn() as c:
            return [dict(r) for r in c.execute(
                "SELECT h.match_id, h.data, m.started_at, m.arena, m.team0_score, m.team1_score,"
                " s.team_num, s.score, m.winner_team_num = s.team_num AS won"
                " FROM match_habits h JOIN matches m ON m.id = h.match_id"
                " JOIN match_player_stats s ON s.match_id = h.match_id AND s.primary_id = h.primary_id"
                " WHERE h.primary_id = ? ORDER BY m.started_at DESC", (primary_id,))]

    def resolve_match_id(self, prefix: str) -> str | None:
        """Full match id for a short link. Exact id wins; otherwise the newest
        match whose id starts with the prefix (6+ hex characters)."""
        with self._conn() as c:
            row = c.execute("SELECT id FROM matches WHERE id = ?", (prefix,)).fetchone()
            if row is None and len(prefix) >= 6 and all(
                    ch in "0123456789abcdefABCDEF" for ch in prefix):
                row = c.execute(
                    "SELECT id FROM matches WHERE id LIKE ? ORDER BY started_at DESC LIMIT 1",
                    (prefix + "%",)).fetchone()
        return row[0] if row else None

    def save_raw_event(self, received_at: float, match_id: str | None, event: str, payload: str) -> None:
        with self._conn(scoped=False) as c:
            c.execute(
                "INSERT INTO raw_events (received_at, match_id, event, payload) VALUES (?, ?, ?, ?)",
                (received_at, match_id, event, payload),
            )

    def save_raw_events_bulk(self, rows: Iterable[tuple[float, str | None, str, str]]) -> None:
        with self._conn(scoped=False) as c:
            c.executemany(
                "INSERT INTO raw_events (received_at, match_id, event, payload) VALUES (?, ?, ?, ?)",
                rows,
            )

    # --- users (multi-user sync) --------------------------------------------

    def create_user(self, primary_id: str, display_name: str,
                    discord_id: str | None = None) -> dict:
        import time, uuid
        user_id = str(uuid.uuid4())
        api_key = uuid.uuid4().hex + uuid.uuid4().hex  # 64 hex chars
        with self._conn(scoped=False) as c:
            c.execute(
                "INSERT INTO users (user_id, discord_id, primary_id, display_name, api_key, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (user_id, discord_id, primary_id, display_name, api_key, time.time()),
            )
        return {"user_id": user_id, "discord_id": discord_id, "primary_id": primary_id,
                "display_name": display_name, "api_key": api_key}

    def get_user_by_api_key(self, api_key: str) -> dict | None:
        with self._conn(scoped=False) as c:
            r = c.execute("SELECT * FROM users WHERE api_key = ?", (api_key,)).fetchone()
        return dict(r) if r else None

    def get_user_by_primary_id(self, primary_id: str) -> dict | None:
        with self._conn(scoped=False) as c:
            r = c.execute("SELECT * FROM users WHERE primary_id = ?", (primary_id,)).fetchone()
        return dict(r) if r else None

    def has_played(self, primary_id: str) -> bool:
        """True when this player already has games here (or is someone's second account)."""
        if primary_id in PLAYER_ALIASES:
            return True
        with self._conn(scoped=False) as c:
            return c.execute("SELECT 1 FROM match_player_stats WHERE primary_id = ? LIMIT 1",
                             (primary_id,)).fetchone() is not None

    def list_users(self) -> list[dict]:
        with self._conn(scoped=False) as c:
            rows = c.execute(
                "SELECT user_id, discord_id, primary_id, display_name, created_at "
                "FROM users ORDER BY created_at ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def upsert_uploaded_match(self, payload: dict, owner_primary_id: str) -> dict:
        """Apply a match-summary upload from a friend's client.

        - `matches` row: first writer wins (INSERT OR IGNORE).
        - `my_row` (the uploader's own player row, matched by owner_primary_id):
          always UPSERTed — same user can re-upload to fix their own stats.
        - `other_rows`: inserted only if no row exists for (match_id, primary_id)
          yet — first writer wins so friends can't overwrite each other.

        Returns counts: {created_match, my_row_updated, others_inserted, others_skipped}.
        """
        match_id = payload["match_id"]
        result = {"created_match": False, "my_row_updated": False,
                  "others_inserted": 0, "others_skipped": 0}

        def _canon(row: dict) -> dict:
            """Fold alias accounts into their canonical identity BEFORE any
            delete/exists checks. Doing it only at insert time (the old way)
            meant an alias-account re-upload deleted nothing (DELETE targeted
            the alias pid) and the re-insert was OR IGNOREd — a silent no-op."""
            a = PLAYER_ALIASES.get(row.get("primary_id"))
            if a:
                return {**row, "name": a[0], "primary_id": a[1]}
            return {**row, "primary_id": bot_row_id(row["primary_id"], row["name"])}

        owner_alias = PLAYER_ALIASES.get(owner_primary_id)
        canonical_owner = owner_alias[1] if owner_alias else owner_primary_id

        with self._conn(scoped=False) as c:
            # The same game has reached us under a second MatchGuid before
            # (4 pairs in central.db). Same arena + final score + a start within
            # 5 min + the same people = the match we have. Two real games never
            # overlap in time, so a quick rematch is not a twin.
            twin = c.execute(
                "SELECT m.id FROM matches m JOIN match_player_stats p ON p.match_id = m.id "
                "WHERE m.id != ? AND m.arena = ? AND m.team0_score = ? AND m.team1_score = ? "
                "AND ABS(m.started_at - ?) < 300 AND p.primary_id = ? "
                "AND m.started_at < ? AND m.ended_at > ? "
                "AND NOT EXISTS (SELECT 1 FROM matches WHERE id = ?) LIMIT 1",
                (match_id, payload["arena"], payload["team0_score"], payload["team1_score"],
                 payload["started_at"], canonical_owner,
                 payload["ended_at"], payload["started_at"], match_id),
            ).fetchone()
            if twin:
                match_id = twin[0]
                result["merged_into"] = match_id
            stored = c.execute(
                "SELECT team0_score, team1_score, winner_team_num, parser_version"
                " FROM matches WHERE id = ?",
                (match_id,),
            ).fetchone()
            result_differs = stored and tuple(stored)[:3] != (
                payload["team0_score"], payload["team1_score"], payload["winner_team_num"])
            if result_differs and self._finishes_partial(c, match_id, payload, canonical_owner):
                for t, col in (("match_player_stats", "match_id"), ("match_extras", "match_id"),
                               ("match_habits", "match_id"), ("raw_events", "match_id"),
                               ("matches", "id")):
                    c.execute(f"DELETE FROM {t} WHERE {col} = ?", (match_id,))
                stored = None
                result["replaced_partial"] = True
            elif result_differs:
                # First writer wins the match row, so a disagreeing result would
                # leave rows that contradict the stored score (and get the whole
                # match dropped as "impossible"). Refuse instead of corrupting.
                raise UploadConflict(
                    f"match {match_id} is stored as {stored[0]}-{stored[1]} "
                    f"(winner {stored[2]}); upload says {payload['team0_score']}-"
                    f"{payload['team1_score']} (winner {payload['winner_team_num']})")
            cur = c.execute(
                """
                INSERT OR IGNORE INTO matches
                (id, started_at, ended_at, arena, team0_score, team1_score,
                 team0_name, team1_name, team0_color, team1_color,
                 winner_team_num, is_online, crossbar_hits,
                 regulation_seconds, overtime_seconds, parser_version, playlist_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    match_id, payload["started_at"], payload["ended_at"], payload["arena"],
                    payload["team0_score"], payload["team1_score"],
                    payload["team0_name"], payload["team1_name"],
                    payload.get("team0_color", ""), payload.get("team1_color", ""),
                    payload["winner_team_num"],
                    1 if payload.get("is_online", True) else 0,
                    payload.get("crossbar_hits", 0),
                    payload.get("regulation_seconds", 0), payload.get("overtime_seconds", 0),
                    payload.get("parser_version", 0), payload.get("playlist_id"),
                ),
            )
            result["created_match"] = cur.rowcount > 0
            if payload.get("playlist_id") is not None:
                # A teammate on an older client may have uploaded first.
                c.execute("UPDATE matches SET playlist_id = ? WHERE id = ? AND playlist_id IS NULL",
                          (payload["playlist_id"], match_id))

            # match_extras: first-writer-wins on the heatmap-relevant arrays.
            # Same dedup rule as opponent rows — if one client uploads first and
            # a teammate later uploads the same match, the first writer's
            # touches/goals win.
            c.execute(
                "INSERT OR IGNORE INTO match_extras (match_id, duration_seconds, ball_touches, goal_events) "
                "VALUES (?, ?, ?, ?)",
                (
                    match_id,
                    payload.get("duration_seconds", 0.0),
                    json.dumps(payload.get("ball_touches") or []),
                    json.dumps(payload.get("goal_events") or []),
                ),
            )

            my_row = payload["my_row"]
            if my_row["primary_id"] != owner_primary_id:
                raise ValueError(
                    f"my_row.primary_id ({my_row['primary_id']}) does not match "
                    f"authenticated user ({owner_primary_id})"
                )
            my_row = _canon(my_row)

            # my_row: delete any existing row for this owner in this match (matched
            # by canonical primary_id since that's the stored identity) and
            # re-insert fresh. UPSERT semantics for the uploader's own data.
            # Numbers from an older recorder never replace newer ones (a re-sync
            # would undo fix_boost).
            newer = stored and (stored[3] or 0) > payload.get("parser_version", 0) and c.execute(
                "SELECT 1 FROM match_player_stats WHERE match_id = ? AND primary_id = ?"
                " AND ticks_total >= ?",
                (match_id, canonical_owner, 0.9 * (my_row.get("ticks_total") or 0))).fetchone()
            if not newer:
                c.execute(
                    "DELETE FROM match_player_stats WHERE match_id = ? AND primary_id = ?",
                    (match_id, canonical_owner),
                )
            self._insert_player_row(c, match_id, my_row, is_mvp_override=my_row.get("is_mvp", False))
            result["my_row_updated"] = True

            # raw_events: first-writer-wins at match level. If the match
            # already has any raw_events in this DB, leave them alone; the
            # uploading client doesn't get to overwrite an existing snapshot.
            new_raw = payload.get("raw_events") or []
            if new_raw:
                existing = c.execute(
                    "SELECT 1 FROM raw_events WHERE match_id = ? LIMIT 1",
                    (match_id,),
                ).fetchone()
                if not existing:
                    import time as _time
                    now = _time.time()
                    c.executemany(
                        "INSERT INTO raw_events (received_at, match_id, event, payload) "
                        "VALUES (?, ?, ?, ?)",
                        [(now, match_id, e["event"], e["payload"]) for e in new_raw],
                    )
                    result["raw_events_inserted"] = len(new_raw)
                else:
                    result["raw_events_inserted"] = 0
                    result["raw_events_skipped"]  = len(new_raw)

            # other_rows: first writer wins per (canonical) primary_id.
            others = [_canon(r) for r in payload.get("other_rows", [])]
            bot_mvp = _bot_mvp([(r["primary_id"], r["name"], r["team_num"], r.get("score", 0))
                                for r in others if r.get("is_bot") and r.get("is_mvp")],
                               payload["winner_team_num"])
            for r in others:
                if r.get("is_bot"):
                    r["is_mvp"] = bot_mvp == (r["primary_id"], r["name"])
                exists = c.execute(
                    "SELECT 1 FROM match_player_stats WHERE match_id = ? AND primary_id = ?",
                    (match_id, r["primary_id"]),
                ).fetchone()
                if exists:
                    result["others_skipped"] += 1
                    continue
                self._insert_player_row(c, match_id, r, is_mvp_override=r.get("is_mvp", False))
                result["others_inserted"] += 1
            self.apply_raw_name_aliases(c, match_id)
            self.backfill_air_ticks(c, match_id)
            self.derive_missing_mvps(c, match_id)

        return result

    @staticmethod
    def _finishes_partial(c, match_id: str, payload: dict, owner: str) -> bool:
        """True when the stored result was inferred because the uploader left, and
        this upload has the game's own MatchEnded: they rejoined and finished it."""
        def ended(events) -> bool:
            for p in events:
                try:
                    if json.loads(p).get("WinnerTeamNum") == payload["winner_team_num"]:
                        return True
                except (ValueError, AttributeError):
                    pass
            return False

        if payload["match_id"] != match_id or not ended(
                e["payload"] for e in payload.get("raw_events") or [] if e["event"] == "MatchEnded"):
            return False
        have = {r[0] for r in c.execute(
            "SELECT DISTINCT event FROM raw_events WHERE match_id = ?", (match_id,))}
        return bool(have) and "MatchEnded" not in have and c.execute(
            "SELECT 1 FROM match_player_stats WHERE match_id = ? AND primary_id = ?",
            (match_id, owner)).fetchone() is not None

    @staticmethod
    def _insert_player_row(c, match_id: str, r: dict, is_mvp_override: bool) -> None:
        # Fold known alias accounts into their canonical identity at ingest, so
        # re-uploads from the alias account stay merged.
        _alias = PLAYER_ALIASES.get(r.get("primary_id"))
        if _alias:
            r = {**r, "name": _alias[0], "primary_id": _alias[1]}
        c.execute(
            """
            INSERT OR IGNORE INTO match_player_stats
            (match_id, primary_id, name, team_num, goals, shots, assists, saves,
             demos, touches, score, is_bot, is_mvp, platform,
             ticks_total, ticks_on_wall, ticks_on_ground, ticks_in_air,
             ticks_boosting, ticks_supersonic, ticks_zero_boost, ticks_full_boost,
             speed_sum, speed_max, boost_used)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                match_id, r["primary_id"], r["name"], r["team_num"],
                r.get("goals", 0), r.get("shots", 0), r.get("assists", 0),
                r.get("saves", 0), r.get("demos", 0), r.get("touches", 0),
                r.get("score", 0),
                1 if r.get("is_bot", False) else 0,
                1 if is_mvp_override else 0,
                r.get("platform", "Unknown"),
                r.get("ticks_total", 0), r.get("ticks_on_wall", 0),
                r.get("ticks_on_ground", 0), r.get("ticks_in_air", 0),
                r.get("ticks_boosting", 0), r.get("ticks_supersonic", 0),
                r.get("ticks_zero_boost", 0), r.get("ticks_full_boost", 0),
                r.get("speed_sum", 0.0), r.get("speed_max", 0.0),
                r.get("boost_used", 0.0),
            ),
        )

    # --- maintenance --------------------------------------------------------

    def backfill_from_raw_events(self, since_ts: float | None = None, stop=None) -> int:
        """Replay raw_events through MatchAggregator and save any matches that
        aren't already in `matches`. Returns the number of new matches saved.

        If the live ingest is restarted mid-match (or misses MatchCreated for a
        match that's already in progress), the events still land in raw_events
        but no `matches` row is produced. This method recovers them.
        `stop()` turning true raises InterruptedError before anything is saved.
        """
        from .models import EVENT_MODEL
        from .session import run_aggregation

        with self._conn(scoped=False) as c:
            existing_ids = {r[0] for r in c.execute("SELECT id FROM matches")}
            sql = "SELECT event, payload, received_at FROM raw_events"
            params: tuple = ()
            if since_ts is not None:
                # Rows are written in time order, so find the first one after
                # since_ts by halving the id range instead of reading everything.
                lo, hi = c.execute("SELECT coalesce(min(id), 1), coalesce(max(id), 0) + 1"
                                   " FROM raw_events").fetchone()
                while lo < hi:
                    mid = (lo + hi) // 2
                    r = c.execute("SELECT id, received_at FROM raw_events WHERE id >= ?"
                                  " ORDER BY id LIMIT 1", (mid,)).fetchone()
                    if r is None or r[1] >= since_ts:
                        hi = mid
                    else:
                        lo = r[0] + 1
                first = lo
                sql += " WHERE id >= ? ORDER BY id"
                params = (first,)
            else:
                sql += " ORDER BY received_at ASC, id ASC"
            cur = c.execute(sql, params)

            def _iter():
                for event_name, payload_str, received_at in cur:
                    if stop and stop():
                        raise InterruptedError
                    if not event_name:
                        continue
                    try:
                        raw = json.loads(payload_str) if payload_str else {}
                    except Exception:
                        continue
                    model = EVENT_MODEL.get(event_name)
                    parsed = None
                    if model is not None:
                        try:
                            parsed = model.model_validate(raw)
                        except Exception:
                            parsed = None
                    # received_at rides along so recovered matches keep their
                    # real start/end times instead of the replay wall clock.
                    yield event_name, raw, parsed, received_at

            # force=True: salvage forfeits / early-leaves (MatchDestroyed with no
            # MatchEnded) the same way the live ingest does, so this recovery path
            # actually recovers them instead of re-dropping them.
            summaries = run_aggregation(_iter(), force=True)

        saved = 0
        for s in summaries:
            if not s.match_id or s.match_id in existing_ids:
                continue
            try:
                self.save_match(s)
                saved += 1
            except Exception:
                pass
        return saved

    def reaggregate_matches(self) -> dict:
        """Re-run aggregation over raw_events and OVERWRITE existing match rows
        (unlike backfill_from_raw_events, which only inserts MISSING matches).
        Use after fixing an aggregation bug to re-derive corrected stats.

        Only matches that still have their UpdateState tick firehose (i.e. inside
        the retention window) are reprocessed — re-deriving a match whose ticks
        were already pruned would zero out its tick-based stats, so those are
        left exactly as-is and counted as `skipped_pruned`. save_match re-stamps
        the current parser_version on every row it rewrites.

        Returns {'replaced': N, 'skipped_pruned': M, 'with_ticks': K}.
        """
        from .models import EVENT_MODEL
        from .session import run_aggregation

        with self._conn(scoped=False) as c:
            with_ticks = {r[0] for r in c.execute(
                "SELECT DISTINCT match_id FROM raw_events "
                "WHERE event = 'UpdateState' AND match_id IS NOT NULL"
            )}
            existing = {r[0]: r[1:] for r in c.execute(
                "SELECT m.id, m.started_at, m.ended_at, x.duration_seconds FROM matches m "
                "LEFT JOIN match_extras x ON x.match_id = m.id")}
            # Stream the cursor while this connection is open (same shape as
            # backfill_from_raw_events): fetchall() here pulled the entire
            # multi-GB tick firehose into memory at once.
            cur = c.execute(
                "SELECT event, payload, received_at FROM raw_events "
                "ORDER BY received_at ASC, id ASC"
            )

            def _iter():
                for event_name, payload_str, received_at in cur:
                    if not event_name:
                        continue
                    try:
                        raw = json.loads(payload_str) if payload_str else {}
                    except Exception:
                        continue
                    model = EVENT_MODEL.get(event_name)
                    parsed = None
                    if model is not None:
                        try:
                            parsed = model.model_validate(raw)
                        except Exception:
                            parsed = None
                    yield event_name, raw, parsed, received_at

            summaries = run_aggregation(_iter(), force=True)

        replaced = 0
        # force=True so a re-derive keeps forfeits/early-leaves (no MatchEnded)
        # instead of dropping them — consistent with the live ingest path.
        for s in summaries:
            if s.match_id in with_ticks:
                start, end, length = existing.get(s.match_id, (None, None, None))
                if start is not None and not (s.started_at <= end and s.ended_at >= start):
                    # Uploaded events carry the upload moment, not the play moment.
                    s = replace(s, started_at=start, ended_at=end,
                                duration_seconds=length or s.duration_seconds)
                self.save_match(s)  # INSERT OR REPLACE -> overwrite + restamp version
                replaced += 1
        return {
            "replaced": replaced,
            "skipped_pruned": len(existing.keys() - with_ticks),
            "with_ticks": len(with_ticks),
        }

    def prune_raw_events(self, keep_days: int = 7, tick_keep_days: int = 14,
                         vacuum: bool = True, stop=None) -> dict:
        """Drop the bulk high-rate tick events (UpdateState, ClockUpdatedSeconds)
        for matches already aggregated into `matches`, but only once they're
        older than `tick_keep_days`. Keeping ticks for that window leaves room to
        re-derive tick-based stats if an aggregation bug is found before the raw
        source is gone. Lifecycle/scoring events (MatchCreated/Initialized/Ended/
        Destroyed, GoalScored, CrossbarHit, StatfeedEvent) and BallHit are kept
        forever so a match can always be re-aggregated.

        For events with NULL match_id (orphans from missed-MatchCreated), prune
        by `keep_days` since they're not recoverable.

        Deletes in short transactions so a recorder writing to the same DB is
        never locked out; `stop()` turning true raises InterruptedError.

        Returns {'deleted': N, 'bytes_before': X, 'bytes_after': Y}.
        """
        import os as _os
        import time as _time

        path = self.db_path
        bytes_before = _os.path.getsize(path) if path and _os.path.exists(path) else None

        # Keep BallHit events forever - they're sparse (a few per second, not
        # 30/sec like UpdateState) and we need them for kickoff tracking and
        # touch heatmaps on historical matches.
        bulk_events = ("UpdateState",)
        placeholders = ",".join(["?"] * len(bulk_events))
        cutoff = _time.time() - keep_days * 86400
        tick_cutoff = _time.time() - tick_keep_days * 86400

        # Only the 30 Hz ticks go. The clock (one row a second) stays: crossbar
        # counts need it to tell one contact from two.
        def _delete(where: str, params: tuple) -> int:
            total = 0
            while True:
                if stop and stop():
                    raise InterruptedError
                with self._conn(scoped=False) as c:
                    n = c.execute(
                        f"DELETE FROM raw_events WHERE id IN (SELECT id FROM raw_events"
                        f" WHERE {where} AND +event IN ({placeholders})"
                        f" AND received_at < ? LIMIT 5000)", params).rowcount or 0
                total += n
                if n < 5000:
                    return total

        # 1) Aggregated matches: drop ticks once the whole match is past the
        #    retention window, all in one go, so no match is left with a part of
        #    its ticks (reaggregate_matches would take that part for the game).
        with self._conn(scoped=False) as c:
            ids = [r[0] for r in c.execute(
                "SELECT id FROM matches WHERE ended_at < ?", (tick_cutoff,))]
        deleted_aggregated = 0
        for i in ids:
            if stop and stop():
                raise InterruptedError
            with self._conn(scoped=False) as c:
                deleted_aggregated += c.execute(
                    f"DELETE FROM raw_events WHERE match_id = ? AND +event IN ({placeholders})",
                    (i, *bulk_events)).rowcount or 0

        # 2) NULL-match-id orphans older than the cutoff (likely never going to
        #    become matches). Recent NULL events stay because the backfill may
        #    still associate them.
        deleted_orphan = _delete("match_id IS NULL", (*bulk_events, cutoff))

        deleted = deleted_aggregated + deleted_orphan
        if deleted and vacuum:
            try:
                with self._conn(scoped=False) as c:
                    c.execute("VACUUM")
            except Exception:
                pass
        bytes_after = _os.path.getsize(path) if path and _os.path.exists(path) else None
        return {
            "deleted": deleted,
            "deleted_aggregated": deleted_aggregated,
            "deleted_orphan": deleted_orphan,
            "bytes_before": bytes_before,
            "bytes_after": bytes_after,
        }

    # --- reads --------------------------------------------------------------

    def resolve_player_name(self, typed_name: str) -> str | None:
        """Case-insensitive resolve of a typed display name to the exact stored
        spelling, so /player/Chiva_Asesino finds the stored 'Chiva_asesino'
        instead of a false "not found". Returns the most-played matching name
        (a tie-break for the rare case where two spellings differ only in case),
        or None when no player matches at all."""
        if not typed_name:
            return None
        with self._conn(scoped=False) as c:
            row = c.execute(
                """
                SELECT name, COUNT(*) AS n
                FROM match_player_stats
                WHERE name = ? COLLATE NOCASE
                GROUP BY name
                ORDER BY n DESC
                LIMIT 1
                """,
                (typed_name,),
            ).fetchone()
        return row["name"] if row else None

    def lifetime_for(self, primary_id: str | None = None, name: str | None = None) -> dict:
        """Return aggregate lifetime stats for a player, keyed by primary_id
        if given, else falling back to name."""
        if not primary_id and not name:
            return {}

        where = "primary_id = ?" if primary_id else "name = ?"
        arg = primary_id or name

        with self._conn() as c:
            row = c.execute(
                f"""
                SELECT
                    COUNT(DISTINCT mps.match_id) AS matches,
                    SUM(mps.goals)               AS goals,
                    SUM(mps.assists)             AS assists,
                    SUM(mps.saves)               AS saves,
                    SUM(mps.shots)               AS shots,
                    SUM(mps.demos)               AS demos,
                    SUM(mps.is_mvp)              AS mvp_count,
                    SUM(CASE WHEN mps.team_num = m.winner_team_num THEN 1 ELSE 0 END) AS wins
                FROM match_player_stats mps
                JOIN matches m ON m.id = mps.match_id
                WHERE mps.{where}
                """,
                (arg,),
            ).fetchone()
        if not row:
            return {}
        d = dict(row)
        d["losses"] = (d.get("matches") or 0) - (d.get("wins") or 0)
        return d

    def recent_matches(self, primary_id: str | None = None, limit: int = 10) -> list[dict]:
        with self._conn() as c:
            if primary_id:
                rows = c.execute(
                    """
                    SELECT m.*, mps.goals AS my_goals, mps.assists AS my_assists,
                           mps.saves AS my_saves, mps.shots AS my_shots,
                           mps.team_num AS my_team, mps.is_mvp AS my_mvp
                    FROM matches m
                    JOIN match_player_stats mps ON mps.match_id = m.id
                    WHERE mps.primary_id = ?
                    ORDER BY m.started_at DESC
                    LIMIT ?
                    """,
                    (primary_id, limit),
                ).fetchall()
            else:
                rows = c.execute(
                    "SELECT * FROM matches ORDER BY started_at DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [dict(r) for r in rows]
