# ==============================================================================
# Creator: Anshul Vashist
# Email: vashistanshul.7@gmail.com
# LinkedIn: https://www.linkedin.com/in/av-0001/
# ==============================================================================
"""
HoudiniMind — Context engine for the tool loop.

Decides what the model sees on every round. The rules, in order:

  1. Pinned messages (system prompt, plan contract, retrieved knowledge, rules,
     and the user's actual request) are never dropped by history growth.
  2. Old tool results are *cleared*, not deleted: the payload moves to a
     ToolResultStore and the message keeps status, summary and a handle the
     model can pass to `recall_result`.
  3. When history still exceeds the budget, whole call/result groups are dropped
     oldest-first (a tool result is never separated from its call) and replaced
     by a deterministic digest of what those calls did.

No LLM call is made here, so compaction is free, repeatable and works offline.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections import OrderedDict
from typing import Any

from ._tokenizer import count_message_tokens, count_tokens

DIGEST_TAG = "[EARLIER PROGRESS — condensed]"
_CLEARED_KEY = "_cleared"


def _fingerprint(message: dict) -> str:
    content = message.get("content", "")
    if not isinstance(content, str):
        content = json.dumps(content, sort_keys=True, default=str)
    raw = f"{message.get('role', '')}\x00{content}"
    return hashlib.sha1(raw.encode("utf-8", errors="ignore")).hexdigest()


class ToolResultStore:
    """Bounded in-memory store for full tool results that left the context."""

    def __init__(self, max_entries: int = 200):
        self._entries: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._by_hash: dict[str, str] = {}
        self._max_entries = max(1, int(max_entries))
        self._counter = 0
        self._lock = threading.Lock()

    def put(self, tool: str, content: str) -> str:
        digest = hashlib.sha1(content.encode("utf-8", errors="ignore")).hexdigest()
        with self._lock:
            existing = self._by_hash.get(digest)
            if existing in self._entries:
                return existing
            self._counter += 1
            handle = f"r{self._counter}"
            self._entries[handle] = {"tool": tool, "content": content, "hash": digest}
            self._by_hash[digest] = handle
            while len(self._entries) > self._max_entries:
                _old, entry = self._entries.popitem(last=False)
                self._by_hash.pop(entry["hash"], None)
            return handle

    def handles(self) -> list[str]:
        with self._lock:
            return list(self._entries)

    def read(self, handle: str, query: str = "", offset: int = 0, limit: int = 4000) -> dict | None:
        """Return a slice of a stored result, or only the lines matching `query`."""
        with self._lock:
            entry = self._entries.get(str(handle or "").strip())
        if entry is None:
            return None
        text = entry["content"]
        try:
            text = json.dumps(json.loads(text), indent=1, ensure_ascii=False)
        except (TypeError, ValueError):
            pass
        limit = max(200, min(int(limit or 4000), 12000))
        offset = max(0, int(offset or 0))
        if query:
            needle = query.lower()
            lines = text.splitlines()
            keep: set[int] = set()
            for idx, line in enumerate(lines):
                if needle in line.lower():
                    keep.update(range(max(0, idx - 1), min(len(lines), idx + 3)))
            text = "\n".join(lines[i] for i in sorted(keep))
        chunk = text[offset : offset + limit]
        end = offset + len(chunk)
        return {
            "handle": handle,
            "tool": entry["tool"],
            "content": chunk,
            "total_chars": len(text),
            "next_offset": end if end < len(text) else None,
        }


class ContextEngine:
    """Keeps a tool loop's message list inside the model's context window."""

    def __init__(
        self,
        store: ToolResultStore | None = None,
        *,
        keep_recent_results: int = 6,
        clear_over_chars: int = 700,
        max_result_tokens: int = 2000,
        max_messages: int = 60,
        budget_ratio: float = 0.70,
    ):
        self.store = store or ToolResultStore()
        self.keep_recent_results = max(1, int(keep_recent_results))
        self.clear_over_chars = max(200, int(clear_over_chars))
        self.max_result_tokens = max(200, int(max_result_tokens))
        self.max_messages = max(4, int(max_messages))
        self.budget_ratio = min(0.95, max(0.2, float(budget_ratio)))
        self._pinned: set[str] = set()
        self._digest: list[str] = []
        self.last_stats: dict[str, int] = {}

    # ── Turn lifecycle ────────────────────────────────────────────────
    def begin_turn(self, messages: list[dict]) -> None:
        """Pin the turn's instructions: every system message and the request itself."""
        self._pinned = set()
        self._digest = []
        for message in messages:
            if message.get("role") == "system":
                self._pinned.add(_fingerprint(message))
        self.pin_last_user(messages)

    def pin(self, message: dict) -> None:
        self._pinned.add(_fingerprint(message))

    def pin_last_user(self, messages: list[dict]) -> None:
        for message in reversed(messages):
            if message.get("role") == "user":
                self._pinned.add(_fingerprint(message))
                return

    def _is_pinned(self, message: dict, index: int) -> bool:
        if index == 0 and message.get("role") == "system":
            return True
        return bool(self._pinned) and _fingerprint(message) in self._pinned

    # ── Compaction ────────────────────────────────────────────────────
    def compact(
        self,
        messages: list[dict],
        *,
        context_window: int,
        schema_tokens: int = 0,
        max_messages: int | None = None,
    ) -> list[dict]:
        if not messages:
            return messages
        cap = max(2, int(max_messages or self.max_messages))
        # Schemas are sent with every request, so they compete for the same window.
        # 15% stays free for the reply.
        budget = min(
            int(context_window * self.budget_ratio),
            int(context_window * 0.85) - int(schema_tokens or 0),
        )
        budget = max(budget, int(context_window * 0.25))

        cleared = self._clear_old_results(messages)
        before = len(messages)
        messages = [m for m in cleared if not self._is_digest(m)]

        pinned_idx = {i for i, m in enumerate(messages) if self._is_pinned(m, i)}
        messages, pinned_cost = self._fit_pinned(messages, pinned_idx, budget)

        groups = self._group([i for i in range(len(messages)) if i not in pinned_idx], messages)
        remaining_tokens = budget - pinned_cost
        # The cap applies to history; pinned instructions beyond the first never
        # evict it, otherwise a rich prologue would leave no room to work.
        # One slot is the system prompt and one is reserved for the digest.
        remaining_slots = cap - 2
        kept: set[int] = set()
        dropped: list[list[int]] = []
        full = False
        for position, group in enumerate(reversed(groups)):
            cost = sum(count_message_tokens(messages[i]) for i in group)
            newest = position == 0
            if not full and (
                newest or (cost <= remaining_tokens and len(group) <= remaining_slots)
            ):
                kept.update(group)
                remaining_tokens -= cost
                remaining_slots -= len(group)
            else:
                full = True
                dropped.append(group)

        for group in reversed(dropped):
            for line in self._describe_group([messages[i] for i in group]):
                # Repair passes restart from the same prologue, so the same chat
                # lines are dropped again; list them once.
                if line not in self._digest[-80:]:
                    self._digest.append(line)

        result: list[dict] = []
        digest_message = self._digest_message()
        last_pinned = max(pinned_idx, default=-1)
        for i, message in enumerate(messages):
            if i in pinned_idx:
                result.append(message)
            elif i in kept:
                if digest_message is not None and i > last_pinned:
                    result.append(digest_message)
                    digest_message = None
                result.append(message)
        if digest_message is not None:
            result.append(digest_message)

        self.last_stats = {
            "messages_before": before,
            "messages_after": len(result),
            "tokens": sum(count_message_tokens(m) for m in result),
            "budget": budget,
            "dropped_groups": len(dropped),
        }
        return result

    @staticmethod
    def _is_digest(message: dict) -> bool:
        return message.get("role") == "system" and str(message.get("content") or "").startswith(
            DIGEST_TAG
        )

    def _clear_old_results(self, messages: list[dict]) -> list[dict]:
        tool_idx = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
        recent = set(tool_idx[-self.keep_recent_results :])
        out = list(messages)
        for i in tool_idx:
            message = messages[i]
            content = message.get("content", "")
            if not isinstance(content, str):
                continue
            if i in recent:
                if count_tokens(content) > self.max_result_tokens:
                    out[i] = self._shorten(messages, i, content)
            elif len(content) > self.clear_over_chars:
                out[i] = self._stub(messages, i, content)
        return out

    def _stub(self, messages: list[dict], index: int, content: str) -> dict:
        try:
            parsed = json.loads(content)
        except (TypeError, ValueError):
            parsed = None
        stub: dict[str, Any] = {}
        if isinstance(parsed, dict):
            if parsed.get(_CLEARED_KEY):
                return messages[index]
            stub["status"] = parsed.get("status", "")
            stub["message"] = str(parsed.get("message", ""))[:240]
        else:
            stub["message"] = content[:240]
        handle = self.store.put(self._tool_name(messages, index), content)
        stub[_CLEARED_KEY] = handle
        stub["note"] = f"Full result: recall_result(handle='{handle}')"
        return {**messages[index], "content": json.dumps(stub)}

    def _shorten(self, messages: list[dict], index: int, content: str) -> dict:
        handle = self.store.put(self._tool_name(messages, index), content)
        head_chars = int(self.max_result_tokens * 2.6)
        tail_chars = int(self.max_result_tokens * 0.6)
        shortened = (
            f"{content[:head_chars]}\n[... {len(content) - head_chars - tail_chars} chars omitted; "
            f"full result: recall_result(handle='{handle}') ...]\n{content[-tail_chars:]}"
        )
        return {**messages[index], "content": shortened}

    @staticmethod
    def _tool_name(messages: list[dict], index: int) -> str:
        """Resolve which call a tool message answers (by id, else by position)."""
        message = messages[index]
        if message.get("name"):
            return str(message["name"])
        position = 0
        for j in range(index - 1, -1, -1):
            candidate = messages[j]
            if candidate.get("role") == "tool":
                position += 1
                continue
            calls = candidate.get("tool_calls") or []
            if not calls:
                break
            call_id = message.get("tool_call_id")
            for call in calls:
                if call_id and call.get("id") == call_id:
                    return str((call.get("function") or {}).get("name") or "tool")
            if position < len(calls):
                return str((calls[position].get("function") or {}).get("name") or "tool")
            break
        return "tool"

    def _fit_pinned(
        self, messages: list[dict], pinned_idx: set[int], budget: int
    ) -> tuple[list[dict], int]:
        """Trim the largest pinned blocks if instructions alone would fill the window."""
        messages = list(messages)
        costs = {i: count_message_tokens(messages[i]) for i in pinned_idx}
        allowance = int(budget * 0.75)
        last_user = max((i for i in pinned_idx if messages[i].get("role") == "user"), default=-1)
        trimmable = [i for i in pinned_idx if i not in {0, last_user}]
        while sum(costs.values()) > allowance and trimmable:
            largest = max(trimmable, key=lambda i: costs[i])
            content = messages[largest].get("content", "")
            if costs[largest] <= 200 or not isinstance(content, str):
                break
            messages[largest] = {
                **messages[largest],
                "content": content[: int(len(content) * 0.6)] + "\n[... trimmed to fit context]",
            }
            self._pinned.add(_fingerprint(messages[largest]))
            costs[largest] = count_message_tokens(messages[largest])
        return messages, sum(costs.values())

    @staticmethod
    def _group(indices: list[int], messages: list[dict]) -> list[list[int]]:
        """Group each assistant tool call with the results that answer it."""
        groups: list[list[int]] = []
        for i in indices:
            message = messages[i]
            if (
                message.get("role") == "tool"
                and groups
                and (messages[groups[-1][0]].get("tool_calls"))
            ):
                groups[-1].append(i)
            else:
                groups.append([i])
        # A tool result with no preceding call is invalid for every chat API.
        return [g for g in groups if messages[g[0]].get("role") != "tool"]

    def _describe_group(self, group: list[dict]) -> list[str]:
        head = group[0]
        calls = head.get("tool_calls") or []
        if not calls:
            role = head.get("role")
            text = " ".join(str(head.get("content") or "").split())
            if role in {"user", "assistant"} and text and not text.startswith("["):
                return [f"- {role} said: {text[:140]}"]
            return []
        lines = []
        for n, call in enumerate(calls):
            fn = call.get("function") or {}
            args = fn.get("arguments", {})
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    args = {}
            brief = ", ".join(
                f"{k}={str(v)[:48]}" for k, v in list((args or {}).items())[:4] if v is not None
            )
            status = ""
            if n + 1 < len(group):
                try:
                    parsed = json.loads(group[n + 1].get("content") or "{}")
                    status = str(parsed.get("status") or "")
                    if status == "error":
                        status = f"error: {str(parsed.get('message', ''))[:90]}"
                except (TypeError, ValueError, AttributeError):
                    status = ""
            lines.append(f"- {fn.get('name', 'tool')}({brief}) → {status or 'done'}")
        return lines

    def _digest_message(self) -> dict | None:
        if not self._digest:
            return None
        lines = self._digest[-40:]
        omitted = len(self._digest) - len(lines)
        header = f"{DIGEST_TAG}\nTool calls listed here already ran. Do not repeat them."
        if omitted:
            header += f" ({omitted} older entries omitted.)"
        return {"role": "system", "content": header + "\n" + "\n".join(lines)}
