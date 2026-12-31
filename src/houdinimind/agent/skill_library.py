# ==============================================================================
# Creator: Anshul Vashist
# Email: vashistanshul.7@gmail.com
# LinkedIn: https://www.linkedin.com/in/av-0001/
# ==============================================================================
"""
HoudiniMind — Instruction skills with progressive disclosure.

A skill is a folder holding a SKILL.md: frontmatter (name, description) plus a
procedure. Only the one-line descriptions of the few skills relevant to a request
enter the prompt; the body is read when the model calls `load_skill`.

Skills come from two places:
  - `skills/library/` ships with HoudiniMind.
  - `<data_dir>/skills/` holds the studio's own, plus `learned/`, which is written
    when the artist accepts a build. Nothing is learned from a turn a human has
    not approved, so a wrong-looking result never turns into a habit.

(The separate Python plugin loader in this package adds *tools*; this adds *know-how*.)
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from ..rag.bm25 import BM25

_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]{1,62}")
_STOPWORDS = frozenset(
    "a an and are as at be build by create for from in into is it make me my of on or please "
    "set setup some that the this to up use using want with".split()
)


@dataclass
class InstructionSkill:
    name: str
    description: str
    path: str
    source: str  # "builtin" | "user" | "learned"
    body: str = ""
    meta: dict[str, str] = field(default_factory=dict)


def slugify(text: str, max_words: int = 6) -> str:
    words = [w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if w not in _STOPWORDS]
    slug = "-".join(words[:max_words])[:60].strip("-")
    return slug if _NAME_RE.fullmatch(slug) else ""


def _parse_skill(text: str) -> tuple[dict[str, str], str]:
    match = re.match(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", text, re.DOTALL)
    if not match:
        return {}, text
    meta: dict[str, str] = {}
    for line in match.group(1).splitlines():
        key, sep, value = line.partition(":")
        if sep and key.strip():
            meta[key.strip().lower()] = value.strip().strip("\"'")
    return meta, match.group(2).strip()


class SkillLibrary:
    def __init__(self, data_dir: str, builtin_dir: str | None = None):
        self.builtin_dir = builtin_dir or os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "skills", "library"
        )
        self.user_dir = os.path.join(data_dir, "skills")
        self.learned_dir = os.path.join(self.user_dir, "learned")
        self._skills: dict[str, InstructionSkill] = {}
        self._errors: dict[str, str] = {}
        self._index: BM25 | None = None
        self._names: list[str] = []
        self._lock = threading.RLock()
        self.reload()

    # ── Discovery ─────────────────────────────────────────────────────
    def reload(self) -> int:
        skills: dict[str, InstructionSkill] = {}
        errors: dict[str, str] = {}
        # Later sources win, so a studio can override a shipped skill by name.
        for source, root in (
            ("builtin", self.builtin_dir),
            ("learned", self.learned_dir),
            ("user", self.user_dir),
        ):
            if not os.path.isdir(root):
                continue
            for entry in sorted(os.listdir(root)):
                path = os.path.join(root, entry, "SKILL.md")
                if not os.path.isfile(path):
                    continue
                try:
                    with open(path, encoding="utf-8") as f:
                        meta, body = _parse_skill(f.read())
                except (OSError, UnicodeDecodeError) as exc:
                    errors[entry] = str(exc)
                    continue
                name = meta.get("name") or entry
                if not meta.get("description") or not body or not _NAME_RE.fullmatch(name):
                    errors[entry] = "needs a valid name, a description and a body"
                    continue
                skills[name] = InstructionSkill(
                    name=name,
                    description=meta["description"][:300],
                    path=path,
                    source=source,
                    body=body,
                    meta=meta,
                )
        index = BM25()
        names = list(skills)
        index.index(
            [
                f"{n.replace('-', ' ')} {skills[n].description} {skills[n].meta.get('keywords', '')}"
                for n in names
            ]
        )
        with self._lock:
            self._skills, self._errors, self._index, self._names = skills, errors, index, names
        return len(skills)

    @property
    def errors(self) -> dict[str, str]:
        return dict(self._errors)

    def all(self) -> list[InstructionSkill]:
        with self._lock:
            return list(self._skills.values())

    def get(self, name: str) -> InstructionSkill | None:
        with self._lock:
            return self._skills.get(str(name or "").strip().lower())

    def search(self, query: str, limit: int = 4) -> list[InstructionSkill]:
        with self._lock:
            if not self._names or self._index is None:
                return []
            terms = [t for t in re.findall(r"[a-z0-9]+", (query or "").lower())]
            text = " ".join(t for t in terms if t not in _STOPWORDS)
            if not text:
                return []
            hits = self._index.top_k(text, k=limit, min_score=0.3)
            return [self._skills[self._names[i]] for i, _score in hits]

    def render_index(self, query: str, limit: int = 4) -> str:
        """The only skill text that reaches the prompt unasked."""
        hits = self.search(query, limit)
        if not hits:
            return ""
        lines = [
            "[AVAILABLE SKILLS]",
            "Tested procedures that look relevant. If one fits the request, call "
            "load_skill(name) before building; ignore them if none fits.",
        ]
        for skill in hits:
            origin = " (approved by this artist)" if skill.source == "learned" else ""
            lines.append(f"- {skill.name}{origin}: {skill.description[:180]}")
        return "\n".join(lines)

    # ── Learning ──────────────────────────────────────────────────────
    def learn(
        self,
        goal: str,
        calls: list[dict[str, Any]],
        *,
        verification: str = "",
        min_writes: int = 4,
    ) -> InstructionSkill | None:
        """Write a skill from the calls of a build the artist accepted."""
        name = slugify(goal)
        if not name or len(calls) < min_writes:
            return None
        existing = self.get(name)
        if existing is not None and existing.source != "learned":
            name = f"{name[:50]}-learned"
        description = " ".join(goal.split())[:200].replace("---", "—")
        steps = []
        for number, call in enumerate(calls[:60], 1):
            args = json.dumps(call.get("args") or {}, ensure_ascii=False, default=str)
            if len(args) > 1200:
                args = args[:1200] + " …(truncated)"
            steps.append(f"{number}. `{call.get('tool')}` {args}")
        body = "\n".join(
            [
                "---",
                f"name: {name}",
                f"description: {description}",
                "status: approved-by-artist",
                f"learned: {time.strftime('%Y-%m-%d')}",
                "---",
                f"# {description}",
                "",
                "These calls produced a result the artist accepted. Reuse the structure and the",
                "parameter choices; adapt paths, names and sizes to the current scene and request.",
                "",
                "## Steps",
                *steps,
                *(["", "## Verification at the time", verification[:800]] if verification else []),
                "",
            ]
        )
        folder = os.path.join(self.learned_dir, name)
        path = os.path.join(folder, "SKILL.md")
        os.makedirs(folder, exist_ok=True)
        tmp = f"{path}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(body)
        os.replace(tmp, path)
        self.reload()
        return self.get(name)

    def forget(self, name: str) -> bool:
        """Delete a learned skill. Shipped and hand-written skills are left alone."""
        skill = self.get(name)
        if skill is None or skill.source != "learned":
            return False
        os.remove(skill.path)
        try:
            os.rmdir(os.path.dirname(skill.path))
        except OSError:
            pass  # the artist put other files there
        self.reload()
        return True
