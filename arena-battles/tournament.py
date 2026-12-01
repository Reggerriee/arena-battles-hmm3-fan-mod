"""Host-side persistence for a single Arena Battles tournament database."""

import json
import sqlite3
from contextlib import contextmanager
from itertools import combinations
from pathlib import Path


class Tournament:
    MAX_PLAYERS = 4

    def __init__(self, path: Path, build_id: str):
        if not build_id:
            raise ValueError("A build ID is required")
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS tournament (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                build_id TEXT NOT NULL,
                started INTEGER NOT NULL DEFAULT 0 CHECK (started IN (0, 1))
            );
            CREATE TABLE IF NOT EXISTS players (
                id INTEGER PRIMARY KEY,
                account_id TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                draft TEXT
            );
            CREATE TABLE IF NOT EXISTS matches (
                id INTEGER PRIMARY KEY,
                first_player INTEGER NOT NULL REFERENCES players(id),
                second_player INTEGER NOT NULL REFERENCES players(id),
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'running', 'complete')),
                attempt INTEGER NOT NULL DEFAULT 0,
                winner INTEGER REFERENCES players(id),
                first_xp INTEGER NOT NULL DEFAULT 0 CHECK (first_xp >= 0),
                second_xp INTEGER NOT NULL DEFAULT 0 CHECK (second_xp >= 0),
                UNIQUE (first_player, second_player),
                CHECK (first_player < second_player),
                CHECK (winner IS NULL OR winner IN (first_player, second_player))
            );
        """)
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO tournament(id, build_id) VALUES (1, ?)", (build_id,))
        if self.db.execute("SELECT build_id FROM tournament").fetchone()[0] != build_id:
            self.db.close()
            raise ValueError("Tournament was created with a different build")

    def close(self):
        self.db.close()

    @contextmanager
    def _write(self):
        # Serialize checks and state changes across connections to the same tournament.
        self.db.execute("BEGIN IMMEDIATE")
        with self.db:
            yield

    def add_player(self, account_id: str, name: str):
        if not account_id.strip() or not name.strip():
            raise ValueError("Player account ID and display name are required")
        with self._write():
            if self.db.execute("SELECT 1 FROM players WHERE account_id = ?", (account_id,)).fetchone():
                return
            if self.db.execute("SELECT started FROM tournament").fetchone()[0]:
                raise ValueError("The roster is locked")
            if self.db.execute("SELECT COUNT(*) FROM players").fetchone()[0] >= self.MAX_PLAYERS:
                raise ValueError("The tournament is full")
            self.db.execute("INSERT INTO players(account_id, name) VALUES (?, ?)", (account_id, name))

    def start(self):
        with self._write():
            if self.db.execute("SELECT started FROM tournament").fetchone()[0]:
                return
            players = self.db.execute("SELECT id FROM players ORDER BY id").fetchall()
            if len(players) < 2:
                raise ValueError("At least two players are required")
            pairs = combinations((player["id"] for player in players), 2)
            self.db.executemany("INSERT INTO matches(first_player, second_player) VALUES (?, ?)", pairs)
            self.db.execute("UPDATE tournament SET started = 1")

    def lock_draft(self, account_id: str, draft: dict):
        """Persist a complete draft already validated by the authoritative game adapter."""
        if not isinstance(draft, dict) or not draft:
            raise ValueError("A complete draft is required")
        snapshot = json.dumps(draft, sort_keys=True, allow_nan=False)
        with self._write():
            if not self.db.execute("SELECT started FROM tournament").fetchone()[0]:
                raise ValueError("Start the tournament before locking drafts")
            player = self.db.execute("SELECT draft FROM players WHERE account_id = ?", (account_id,)).fetchone()
            if player is None:
                raise ValueError("Player is not in the tournament")
            if player["draft"] == snapshot:
                return
            if player["draft"] is not None:
                raise ValueError("The draft is locked")
            self.db.execute("UPDATE players SET draft = ? WHERE account_id = ?", (snapshot, account_id))

    def begin_next_match(self, *, restart_interrupted: bool = False):
        """Produce detached draft copies for a new battle and its attempt number."""
        with self._write():
            if self.db.execute("SELECT 1 FROM players WHERE draft IS NULL").fetchone():
                raise ValueError("Waiting for all players to lock their drafts")
            match = self.db.execute("""
                SELECT matches.id, matches.status, matches.attempt,
                       first.account_id AS first_account, first.draft AS first_draft,
                       second.account_id AS second_account, second.draft AS second_draft
                FROM matches
                JOIN players AS first ON first.id = matches.first_player
                JOIN players AS second ON second.id = matches.second_player
                WHERE matches.status != 'complete'
                ORDER BY matches.id LIMIT 1
            """).fetchone()
            if match is None:
                return None
            if match["status"] == "running" and not restart_interrupted:
                raise ValueError("A match is already running")
            attempt = match["attempt"] + 1
            self.db.execute("UPDATE matches SET status = 'running', attempt = ? WHERE id = ?", (attempt, match["id"]))
            return {
                "id": match["id"],
                "attempt": attempt,
                "players": (match["first_account"], match["second_account"]),
                "drafts": (json.loads(match["first_draft"]), json.loads(match["second_draft"])),
            }

    def complete_match(self, match_id: int, attempt: int, winner: str | None, first_xp: int, second_xp: int):
        """Store a server-reported result. A null winner represents a draw."""
        if any(type(xp) is not int or xp < 0 for xp in (first_xp, second_xp)):
            raise ValueError("XP must be a nonnegative integer for each side")
        with self._write():
            match = self.db.execute("""
                SELECT matches.*, first.account_id AS first_account, second.account_id AS second_account
                FROM matches
                JOIN players AS first ON first.id = matches.first_player
                JOIN players AS second ON second.id = matches.second_player
                WHERE matches.id = ?
            """, (match_id,)).fetchone()
            if match is None or match["attempt"] != attempt or match["status"] == "pending":
                raise ValueError("Unknown or inactive match attempt")
            candidates = {match["first_account"]: match["first_player"], match["second_account"]: match["second_player"]}
            if winner is not None and winner not in candidates:
                raise ValueError("The winner must be one of the two players")
            result = (candidates.get(winner), first_xp, second_xp)
            if match["status"] == "complete":
                if result != (match["winner"], match["first_xp"], match["second_xp"]):
                    raise ValueError("The match result is already locked")
                return
            self.db.execute("""
                UPDATE matches SET status = 'complete', winner = ?, first_xp = ?, second_xp = ?
                WHERE id = ?
            """, (*result, match_id))

    def standings(self):
        rows = [dict(row) for row in self.db.execute("""
            SELECT p.account_id, p.name,
                   SUM(CASE WHEN m.winner = p.id THEN 1 ELSE 0 END) AS wins,
                   SUM(CASE WHEN m.winner != p.id THEN 1 ELSE 0 END) AS losses,
                   SUM(CASE WHEN m.id IS NOT NULL AND m.winner IS NULL THEN 1 ELSE 0 END) AS draws,
                   SUM(CASE WHEN m.first_player = p.id THEN m.first_xp
                            WHEN m.second_player = p.id THEN m.second_xp ELSE 0 END) AS xp
            FROM players p LEFT JOIN matches m
                ON m.status = 'complete' AND p.id IN (m.first_player, m.second_player)
            GROUP BY p.id ORDER BY p.id
        """)]
        return {
            "win_loss": sorted(rows, key=lambda row: -row["wins"]),
            "xp": sorted(rows, key=lambda row: -row["xp"]),
        }
