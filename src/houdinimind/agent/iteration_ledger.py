# ==============================================================================
# Creator: Anshul Vashist
# Email: vashistanshul.7@gmail.com
# LinkedIn: https://www.linkedin.com/in/av-0001/
# ==============================================================================
"""
HoudiniMind — Look-dev iteration ledger.

The agent can tell whether a simulation cooked; only the artist can tell whether it
looks right. Each version handed over for review is stored with the parameters that
produced it and the artist's verdict, so the next iteration starts from "v3 was too
buoyant at 2.0" rather than from a guess, in this session or a later one.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import time
from contextlib import contextmanager
from typing import Any

VERDICTS = ("approved", "revise", "rejected")
_VAGUE_RE = re.compile(
    r"^\W*(?:(?:does|do|is|are)\s+(?:it|this|that|everything|they)\s+(?:look|looks|ok|okay|good|"
    r"fine|right|correct|work|working|alright)\b.{0,12}|(?:any\s+)?(?:feedback|thoughts|comments)|"
    r"what do you think|how (?:does|is) (?:it|this)(?: look)?|looks? good)\W*$",
    re.IGNORECASE,
)


def is_vague_question(question: str) -> bool:
    return len((question or "").split()) < 4 or bool(_VAGUE_RE.match(question.strip()))


class IterationLedger:
    def __init__(self, db_path: str):
        self.db_path = db_path
        os.makedirs(os.path.dirname(db_path), exist_ok=True)
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS iterations (
                    id          INTEGER PRIMARY KEY AUTOINCREMENT,
                    effect      TEXT NOT NULL,
                    version     INTEGER NOT NULL,
                    scene       TEXT NOT NULL DEFAULT '',
                    summary     TEXT NOT NULL,
                    parameters  TEXT NOT NULL DEFAULT '{}',
                    outputs     TEXT NOT NULL DEFAULT '[]',
                    questions   TEXT NOT NULL DEFAULT '[]',
                    verdict     TEXT NOT NULL DEFAULT 'pending',
                    feedback    TEXT NOT NULL DEFAULT '',
                    created_ts  REAL NOT NULL,
                    reviewed_ts REAL
                );
                CREATE INDEX IF NOT EXISTS idx_iterations_effect ON iterations(effect, version);
                CREATE INDEX IF NOT EXISTS idx_iterations_verdict ON iterations(verdict);
                """
            )

    @contextmanager
    def _conn(self):
        conn = sqlite3.connect(self.db_path, timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _key(effect: str) -> str:
        return " ".join((effect or "").lower().split())[:120]

    @staticmethod
    def _row(row: sqlite3.Row) -> dict[str, Any]:
        item = dict(row)
        for name, fallback in (("parameters", {}), ("outputs", []), ("questions", [])):
            try:
                item[name] = json.loads(item[name])
            except (TypeError, ValueError):
                item[name] = fallback
        return item

    def open_review(
        self,
        effect: str,
        summary: str,
        *,
        parameters: dict[str, Any] | None = None,
        outputs: list[str] | None = None,
        questions: list[str] | None = None,
        scene: str = "",
    ) -> dict[str, Any]:
        key = self._key(effect)
        if not key:
            raise ValueError("effect name is required")
        with self._conn() as conn:
            conn.execute("BEGIN IMMEDIATE")
            latest = conn.execute(
                "SELECT COALESCE(MAX(version), 0) FROM iterations WHERE effect=? AND scene=?",
                (key, scene),
            ).fetchone()[0]
            cursor = conn.execute(
                """
                INSERT INTO iterations
                    (effect, version, scene, summary, parameters, outputs, questions, created_ts)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    key,
                    latest + 1,
                    scene,
                    summary[:1000],
                    json.dumps(parameters or {}, default=str),
                    json.dumps(outputs or [], default=str),
                    json.dumps(questions or [], default=str),
                    time.time(),
                ),
            )
            row = conn.execute(
                "SELECT * FROM iterations WHERE id=?", (cursor.lastrowid,)
            ).fetchone()
        return self._row(row)

    def record_verdict(self, iteration_id: int, verdict: str, feedback: str = "") -> dict | None:
        if verdict not in VERDICTS:
            raise ValueError(f"verdict must be one of {', '.join(VERDICTS)}")
        with self._conn() as conn:
            conn.execute(
                "UPDATE iterations SET verdict=?, feedback=?, reviewed_ts=? WHERE id=?",
                (verdict, feedback[:2000], time.time(), int(iteration_id)),
            )
            row = conn.execute("SELECT * FROM iterations WHERE id=?", (int(iteration_id),))
            row = row.fetchone()
        return self._row(row) if row else None

    def pending(self, scene: str = "") -> dict | None:
        """The newest iteration in this scene, if it still awaits a verdict."""
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM iterations WHERE scene=? ORDER BY id DESC LIMIT 1", (scene,)
            ).fetchone()
        item = self._row(row) if row else None
        return item if item and item["verdict"] == "pending" else None

    def history(self, effect: str = "", scene: str = "", limit: int = 6) -> list[dict]:
        query, args = "SELECT * FROM iterations WHERE scene=?", [scene]
        if effect:
            query, args = query + " AND effect=?", [*args, self._key(effect)]
        with self._conn() as conn:
            rows = conn.execute(
                query + " ORDER BY id DESC LIMIT ?", (*args, max(1, int(limit)))
            ).fetchall()
        return [self._row(r) for r in reversed(rows)]

    @staticmethod
    def changes(previous: dict | None, current: dict) -> list[str]:
        """Parameter differences between two versions, as `parm: old → new`."""
        before = (previous or {}).get("parameters") or {}
        after = current.get("parameters") or {}
        return [
            f"{key}: {before[key]} → {after[key]}" if key in before else f"{key} = {after[key]}"
            for key in after
            if before.get(key, object()) != after[key]
        ]

    def render(self, effect: str, scene: str = "", limit: int = 5) -> str:
        rows = self.history(effect, scene, limit)
        lines = []
        previous = None
        for row in rows:
            lines.append(f"v{row['version']} [{row['verdict']}] {row['summary'][:140]}")
            delta = self.changes(previous, row)
            if delta:
                lines.append("   changed: " + "; ".join(delta[:10]))
            if row["feedback"]:
                lines.append(f"   artist: {row['feedback'][:300]}")
            previous = row
        return "\n".join(lines)

    def render_pending(self, scene: str = "") -> str:
        item = self.pending(scene)
        if item is None:
            return ""
        return "\n".join(
            [
                "[ITERATION AWAITING ARTIST REVIEW]",
                f"iteration_id={item['id']} — '{item['effect']}' v{item['version']}",
                self.render(item["effect"], scene),
                "Questions asked: " + " | ".join(str(q) for q in item["questions"][:5]),
                "If the user's message is feedback on this version, first call "
                "record_review(iteration_id, verdict, feedback) with their words, then change only "
                "what the feedback is about. Do not return to values the artist already turned down. "
                "If the message is about something else, ignore this block.",
            ]
        )
