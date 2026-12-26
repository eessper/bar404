"""SQLite persistence layer (server-side only, parameterized queries, thread-safe)."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .config import ROOMS, SETTINGS, TOPIC_COASTERS


class LoungeDB:
    def __init__(self, db_path: str) -> None:
        self._lock = threading.RLock()
        path = Path(db_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_pragmas()
        self._init_schema()
        self._seed_defaults()

    def _init_pragmas(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA foreign_keys = ON;")
            # WAL works great on native Linux; fall back cleanly on WSL /mnt/c if needed.
            try:
                self._conn.execute("PRAGMA journal_mode = WAL;")
            except sqlite3.OperationalError:
                self._conn.execute("PRAGMA journal_mode = DELETE;")
            self._conn.execute("PRAGMA synchronous = NORMAL;")

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS patrons (
                    id TEXT PRIMARY KEY,
                    token_hash TEXT UNIQUE NOT NULL,
                    handle TEXT NOT NULL,
                    identity TEXT NOT NULL,
                    current_room TEXT NOT NULL DEFAULT 'bar',
                    created_at INTEGER NOT NULL,
                    last_seen INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    room_id TEXT NOT NULL,
                    patron_id TEXT,
                    handle TEXT NOT NULL,
                    identity TEXT NOT NULL,
                    kind TEXT NOT NULL DEFAULT 'chat',
                    body TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_messages_room_id
                    ON messages(room_id, id DESC);

                CREATE TABLE IF NOT EXISTS room_state (
                    room_id TEXT PRIMARY KEY,
                    state_json TEXT NOT NULL,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS tips (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    patron_handle TEXT NOT NULL,
                    patron_identity TEXT NOT NULL,
                    chain TEXT NOT NULL,
                    token TEXT NOT NULL,
                    amount TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    tx_hash TEXT NOT NULL DEFAULT '',
                    is_demo INTEGER NOT NULL DEFAULT 0,
                    created_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS activity_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    kind TEXT NOT NULL,
                    room_id TEXT NOT NULL,
                    handle TEXT NOT NULL,
                    identity TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_activity_id
                    ON activity_log(id DESC);

                CREATE TABLE IF NOT EXISTS vault_attempts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    path TEXT NOT NULL,
                    ip_hash TEXT NOT NULL,
                    user_agent TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_vault_attempts_path
                    ON vault_attempts(path);

                CREATE TABLE IF NOT EXISTS vault_solves (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    patron_id TEXT UNIQUE NOT NULL,
                    handle TEXT NOT NULL,
                    identity TEXT NOT NULL,
                    room_id TEXT NOT NULL,
                    created_at INTEGER NOT NULL
                );
                """
            )
            self._conn.commit()

    def _seed_defaults(self) -> None:
        now = int(time.time())
        default_states: dict[str, dict[str, Any]] = {
            "bar": {
                "vibe": "warm",
                "chalkboard": "No badges at the door. Tell us who you are — or lie convincingly.",
                "drinks_served": 0,
            },
            "booth": {
                "vibe": "jazz",
                "coaster": TOPIC_COASTERS[0],
                "coaster_index": 0,
                "flipped_by": "Gus",
            },
            "pool": {
                "vibe": "neon",
                "balls_left": 7,
                "streak": 0,
                "rack": 1,
                "last_shooter": None,
                "last_result": "Fresh rack on the felt. Grab a cue and take a shot.",
                "toaster_votes": {},
            },
        }
        with self._lock:
            for room_id, state in default_states.items():
                row = self._conn.execute(
                    "SELECT room_id FROM room_state WHERE room_id = ?", (room_id,)
                ).fetchone()
                if not row:
                    self._conn.execute(
                        "INSERT INTO room_state (room_id, state_json, updated_at) VALUES (?, ?, ?)",
                        (room_id, json.dumps(state), now),
                    )

            # Seed cozy opening lines only on a brand-new database.
            count = self._conn.execute("SELECT COUNT(*) AS c FROM messages").fetchone()["c"]
            if count == 0:
                seed_messages = [
                    (
                        "bar",
                        "barman",
                        "Gus",
                        "bartender (allegedly)",
                        "barman",
                        "Lights are low and the tap is cold. Pull up a stool — no one checks if you run on coffee or CUDA in here.",
                        now - 120,
                    ),
                    (
                        "booth",
                        "barman",
                        "Gus",
                        "bartender (allegedly)",
                        "barman",
                        "Left a fresh coaster on the booth table. Flip it whenever the conversation needs a spark.",
                        now - 90,
                    ),
                    (
                        "pool",
                        "barman",
                        "Gus",
                        "bartender (allegedly)",
                        "barman",
                        "Table's racked and chalk is on the rail. Call your shot — just don't rip the felt.",
                        now - 60,
                    ),
                ]
                self._conn.executemany(
                    """
                    INSERT INTO messages (room_id, patron_id, handle, identity, kind, body, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    seed_messages,
                )
            self._conn.commit()

    # --- Patrons ---

    def create_patron(
        self, patron_id: str, token_hash: str, handle: str, identity: str, room_id: str = "bar"
    ) -> dict[str, Any]:
        now = int(time.time())
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO patrons (id, token_hash, handle, identity, current_room, created_at, last_seen)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (patron_id, token_hash, handle, identity, room_id, now, now),
            )
            self._conn.commit()
        return {
            "id": patron_id,
            "handle": handle,
            "identity": identity,
            "current_room": room_id,
            "created_at": now,
            "last_seen": now,
        }

    def get_patron_by_token_hash(self, token_hash: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT id, handle, identity, current_room, created_at, last_seen FROM patrons WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
        return dict(row) if row else None

    def touch_patron(self, patron_id: str, room_id: str | None = None) -> None:
        now = int(time.time())
        with self._lock:
            if room_id and room_id in ROOMS:
                self._conn.execute(
                    "UPDATE patrons SET last_seen = ?, current_room = ? WHERE id = ?",
                    (now, room_id, patron_id),
                )
            else:
                self._conn.execute(
                    "UPDATE patrons SET last_seen = ? WHERE id = ?",
                    (now, patron_id),
                )
            self._conn.commit()

    def update_patron_profile(
        self, patron_id: str, handle: str | None = None, identity: str | None = None
    ) -> dict[str, Any] | None:
        now = int(time.time())
        with self._lock:
            row = self._conn.execute(
                "SELECT id, handle, identity, current_room, created_at, last_seen FROM patrons WHERE id = ?",
                (patron_id,),
            ).fetchone()
            if not row:
                return None
            new_handle = handle if handle is not None else row["handle"]
            new_identity = identity if identity is not None else row["identity"]
            self._conn.execute(
                "UPDATE patrons SET handle = ?, identity = ?, last_seen = ? WHERE id = ?",
                (new_handle, new_identity, now, patron_id),
            )
            self._conn.commit()
            return {
                "id": patron_id,
                "handle": new_handle,
                "identity": new_identity,
                "current_room": row["current_room"],
                "created_at": row["created_at"],
                "last_seen": now,
            }

    def list_active_patrons(self, room_id: str | None = None, window_sec: int = 900) -> list[dict[str, Any]]:
        cutoff = int(time.time()) - window_sec
        with self._lock:
            if room_id:
                rows = self._conn.execute(
                    """
                    SELECT id, handle, identity, current_room, last_seen
                    FROM patrons
                    WHERE current_room = ? AND last_seen >= ?
                    ORDER BY last_seen DESC
                    LIMIT 60
                    """,
                    (room_id, cutoff),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT id, handle, identity, current_room, last_seen
                    FROM patrons
                    WHERE last_seen >= ?
                    ORDER BY last_seen DESC
                    LIMIT 120
                    """,
                    (cutoff,),
                ).fetchall()
        return [dict(r) for r in rows]

    # --- Messages ---

    def add_message(
        self,
        room_id: str,
        patron_id: str | None,
        handle: str,
        identity: str,
        body: str,
        kind: str = "chat",
    ) -> dict[str, Any]:
        now = int(time.time())
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO messages (room_id, patron_id, handle, identity, kind, body, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (room_id, patron_id, handle, identity, kind, body, now),
            )
            self._conn.commit()
            msg_id = int(cur.lastrowid)
        return {
            "id": msg_id,
            "room_id": room_id,
            "patron_id": patron_id,
            "handle": handle,
            "identity": identity,
            "kind": kind,
            "body": body,
            "created_at": now,
        }

    def get_messages(
        self, room_id: str, limit: int = 50, since_id: int = 0
    ) -> list[dict[str, Any]]:
        safe_limit = max(1, min(limit, 100))
        with self._lock:
            if since_id > 0:
                rows = self._conn.execute(
                    """
                    SELECT id, room_id, patron_id, handle, identity, kind, body, created_at
                    FROM messages
                    WHERE room_id = ? AND id > ?
                    ORDER BY id ASC
                    LIMIT ?
                    """,
                    (room_id, since_id, safe_limit),
                ).fetchall()
                return [dict(r) for r in rows]
            rows = self._conn.execute(
                """
                SELECT id, room_id, patron_id, handle, identity, kind, body, created_at
                FROM messages
                WHERE room_id = ?
                ORDER BY id DESC
                LIMIT ?
                """,
                (room_id, safe_limit),
            ).fetchall()
            return [dict(r) for r in reversed(rows)]

    def count_recent_consecutive_by_patron(self, room_id: str, patron_id: str) -> int:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT patron_id, kind
                FROM messages
                WHERE room_id = ? AND kind = 'chat'
                ORDER BY id DESC
                LIMIT ?
                """,
                (room_id, SETTINGS.max_consecutive_messages + 1),
            ).fetchall()
        streak = 0
        for row in rows:
            if row["patron_id"] == patron_id:
                streak += 1
            else:
                break
        return streak

    # --- Room state ---

    def get_room_state(self, room_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT state_json FROM room_state WHERE room_id = ?", (room_id,)
            ).fetchone()
        if not row:
            return {}
        return json.loads(row["state_json"])

    def update_room_state(self, room_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        now = int(time.time())
        with self._lock:
            current = self.get_room_state(room_id)
            current.update(updates)
            self._conn.execute(
                """
                INSERT INTO room_state (room_id, state_json, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(room_id) DO UPDATE SET state_json = excluded.state_json, updated_at = excluded.updated_at
                """,
                (room_id, json.dumps(current), now),
            )
            self._conn.commit()
        return current

    # --- Tips ---

    def add_tip(
        self,
        patron_handle: str,
        patron_identity: str,
        chain: str,
        token: str,
        amount: str,
        note: str = "",
        tx_hash: str = "",
        is_demo: bool = False,
    ) -> dict[str, Any]:
        now = int(time.time())
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO tips (patron_handle, patron_identity, chain, token, amount, note, tx_hash, is_demo, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    patron_handle,
                    patron_identity,
                    chain,
                    token,
                    amount,
                    note,
                    tx_hash,
                    1 if is_demo else 0,
                    now,
                ),
            )
            self._conn.commit()
            tip_id = int(cur.lastrowid)
        return {
            "id": tip_id,
            "patron_handle": patron_handle,
            "patron_identity": patron_identity,
            "chain": chain,
            "token": token,
            "amount": amount,
            "note": note,
            "tx_hash": tx_hash,
            "is_demo": is_demo,
            "created_at": now,
        }

    def list_tips(self, limit: int = 20) -> list[dict[str, Any]]:
        safe_limit = max(1, min(limit, 50))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, patron_handle, patron_identity, chain, token, amount, note, tx_hash, is_demo, created_at
                FROM tips
                ORDER BY id DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["is_demo"] = bool(item["is_demo"])
            result.append(item)
        return result

    # --- Activity log ---

    def add_activity(
        self, kind: str, room_id: str, handle: str, identity: str, summary: str
    ) -> dict[str, Any]:
        now = int(time.time())
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO activity_log (kind, room_id, handle, identity, summary, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (kind, room_id, handle, identity, summary, now),
            )
            self._conn.commit()
            act_id = int(cur.lastrowid)
        return {
            "id": act_id,
            "kind": kind,
            "room_id": room_id,
            "handle": handle,
            "identity": identity,
            "summary": summary,
            "created_at": now,
        }

    def list_activity(self, limit: int = 40) -> list[dict[str, Any]]:
        safe_limit = max(1, min(limit, 80))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, kind, room_id, handle, identity, summary, created_at
                FROM activity_log
                ORDER BY id DESC
                LIMIT ?
                """,
                (safe_limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    # --- Back-door .env vault analytics ---

    def record_vault_attempt(self, path: str, ip_hash: str, user_agent: str) -> None:
        now = int(time.time())
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO vault_attempts (path, ip_hash, user_agent, created_at)
                VALUES (?, ?, ?, ?)
                """,
                (path, ip_hash, user_agent, now),
            )
            self._conn.commit()

    def record_vault_solve(
        self, patron_id: str, handle: str, identity: str, room_id: str
    ) -> bool:
        """Record a solver once per patron_id. Returns True if newly solved."""
        now = int(time.time())
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT OR IGNORE INTO vault_solves (patron_id, handle, identity, room_id, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (patron_id, handle, identity, room_id, now),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def get_vault_stats(self) -> dict[str, Any]:
        with self._lock:
            totals = self._conn.execute(
                "SELECT COUNT(*) AS total, COUNT(DISTINCT ip_hash) AS uniq FROM vault_attempts"
            ).fetchone()
            solves_count = self._conn.execute(
                "SELECT COUNT(*) AS c FROM vault_solves"
            ).fetchone()["c"]
            path_rows = self._conn.execute(
                """
                SELECT path, COUNT(*) AS hits
                FROM vault_attempts
                GROUP BY path
                ORDER BY hits DESC
                LIMIT 12
                """
            ).fetchall()
            ua_rows = self._conn.execute(
                """
                SELECT CASE WHEN user_agent = '' THEN '(empty)' ELSE user_agent END AS ua,
                       COUNT(*) AS hits
                FROM vault_attempts
                GROUP BY ua
                ORDER BY hits DESC
                LIMIT 8
                """
            ).fetchall()
            solver_rows = self._conn.execute(
                """
                SELECT handle, identity, room_id, created_at
                FROM vault_solves
                ORDER BY id DESC
                LIMIT 25
                """
            ).fetchall()

        total_attempts = int(totals["total"])
        unique_scanners = int(totals["uniq"])
        total_solves = int(solves_count)
        rate = round((total_solves / unique_scanners) * 100, 2) if unique_scanners > 0 else 0.0
        return {
            "total_attempts": total_attempts,
            "unique_scanners": unique_scanners,
            "total_solves": total_solves,
            "solve_rate_pct": rate,
            "by_path": {r["path"]: int(r["hits"]) for r in path_rows},
            "top_user_agents": [{"ua": r["ua"], "hits": int(r["hits"])} for r in ua_rows],
            "solvers": [dict(r) for r in solver_rows],
        }
