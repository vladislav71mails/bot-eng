"""Selection and presentation helpers for the administrator-managed learning catalogue.

This module is deliberately independent from Telegram/VK so its behaviour can be
unit-tested without Supabase credentials or a running bot.
"""
from __future__ import annotations

import random
from collections import defaultdict
from datetime import datetime, timezone

LEVELS = ("A1", "A2", "B1", "B2", "C1", "C2")
TYPE_TO_SKILL = {
    "word": "vocabulary",
    "phrase": "phrases",
    "dialogue": "speaking",
    "listening": "listening",
    "grammar": "grammar",
}
SKILL_TO_TYPES = {
    "vocabulary": ("word",),
    "phrases": ("phrase",),
    "speaking": ("dialogue",),
    "listening": ("listening",),
    "grammar": ("grammar",),
}
BALANCED_SKILLS = ("vocabulary", "phrases", "listening", "speaking", "grammar")


def skill_for_item(item: dict) -> str:
    return TYPE_TO_SKILL.get(str(item.get("item_type") or "").lower(), "vocabulary")


def level_index(level: str) -> int:
    try:
        return LEVELS.index(str(level or "A1").upper())
    except ValueError:
        return 0


def _progress_row(progress_by_id: dict, item: dict) -> dict:
    try:
        return dict(progress_by_id.get(int(item.get("id")), {}) or {})
    except (TypeError, ValueError):
        return {}


def _in_mistakes_pool(progress: dict) -> bool:
    value = progress.get("in_mistakes_pool") if isinstance(progress, dict) else None
    if isinstance(value, str):
        return value.strip().casefold() in {"1", "true", "yes"}
    return bool(value)


def _parsed_review_time(value):
    """Aware datetime of next_review, or None when it is missing or unparseable.

    A trailing Z is UTC. A naive timestamp is treated as UTC, matching the due queue.
    """
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _progress_is_due(progress: dict, now=None) -> bool:
    """True when next_review is present and has already arrived."""
    parsed = _parsed_review_time(progress.get("next_review") if isinstance(progress, dict) else None)
    if parsed is None:
        return False
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    return parsed <= current


def select_items(items: list[dict], skill_levels: list[dict] | dict | None = None,
                 progress: list[dict] | None = None, limit: int = 10,
                 session_type: str = "mixed", rng=None, now=None) -> list[dict]:
    """Choose published items fairly across skills, prioritising due/recently weak items.

    Content is never generated here: every returned item must come from the supplied
    published catalogue. Mixed sessions reserve slots across available skills first.
    "due" keeps only items whose next_review has arrived. "mistakes" keeps only the
    mistakes pool. Both ignore the adaptive level window, because a saved review
    stays eligible. "exam" covers the published catalogue regardless of level.
    """
    rng = rng or random
    limit = max(1, min(int(limit), 50))
    levels = {}
    if isinstance(skill_levels, dict):
        levels = skill_levels
    else:
        levels = {row.get("skill"): row for row in (skill_levels or [])}

    progress_by_id = {int(row["item_id"]): row for row in (progress or []) if row.get("item_id") is not None}
    published = [dict(item) for item in (items or []) if item.get("status") == "published"]
    if session_type == "exam":
        # Exams intentionally cover the complete published catalogue, regardless of adaptive level.
        rng.shuffle(published)
        return published[:limit]

    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    review_only = session_type in {"due", "mistakes"}

    # New learners may have no saved skill estimate yet. In that case, begin
    # at the lowest level actually available for each skill instead of assuming
    # A1 exists; otherwise a catalogue containing only B1+ material would yield
    # an empty lesson forever.
    lowest_available = {}
    for item in published:
        skill = skill_for_item(item)
        item_level = str(item.get("level") or "A1").upper()
        if skill not in lowest_available or level_index(item_level) < level_index(lowest_available[skill]):
            lowest_available[skill] = item_level

    pools = defaultdict(list)
    for item in published:
        if item.get("status") != "published":
            continue
        skill = skill_for_item(item)
        p = _progress_row(progress_by_id, item)
        if session_type == "due" and not _progress_is_due(p, current):
            continue
        if session_type == "mistakes" and not _in_mistakes_pool(p):
            continue
        if not review_only:
            target = levels.get(skill, {})
            saved_level = target.get("cefr_level") if isinstance(target, dict) else None
            target_level = str(saved_level or lowest_available.get(skill) or "A1").upper()
            item_level = str(item.get("level") or "A1").upper()
            # Keep items at the current level and one adjacent level on either side.
            if abs(level_index(item_level) - level_index(target_level)) > 1:
                continue
        row = dict(item)
        row["_skill"] = skill
        row["_progress"] = p
        pools[skill].append(row)

    def rank(row):
        p = row["_progress"]
        mistakes = _in_mistakes_pool(p)
        mastery = int(p.get("mastery_score") or 0)
        attempts = int(p.get("total_attempts") or 0)
        is_due = _progress_is_due(p, current)
        # Prioritise mistake-pool and genuinely due items, then weak/untouched items.
        return (0 if mistakes else 1, 0 if is_due else 1, mastery, attempts, rng.random())

    for skill in pools:
        pools[skill].sort(key=rank)

    selected = []
    seen = set()
    available = [skill for skill in BALANCED_SKILLS if pools.get(skill)]
    # Round-robin gives every available skill a place before any skill dominates.
    while len(selected) < limit and available:
        remaining = []
        for skill in available:
            candidate = next((row for row in pools[skill] if int(row["id"]) not in seen), None)
            if candidate is not None and len(selected) < limit:
                selected.append(candidate)
                seen.add(int(candidate["id"]))
            if any(int(row["id"]) not in seen for row in pools[skill]):
                remaining.append(skill)
        available = remaining
    return selected


def make_choices(item: dict, catalogue: list[dict], count: int = 4, rng=None) -> list[str]:
    """Build unique translation choices for word/phrase items."""
    rng = rng or random
    correct = str(item.get("translation") or "").strip()
    if not correct:
        return []
    seen = {correct.casefold()}
    distractors = []
    for other in catalogue or []:
        if other.get("id") == item.get("id"):
            continue
        value = str(other.get("translation") or "").strip()
        key = value.casefold()
        if value and key not in seen:
            seen.add(key)
            distractors.append(value)
    rng.shuffle(distractors)
    choices = distractors[:max(0, count - 1)] + [correct]
    rng.shuffle(choices)
    return choices


def item_prompt(item: dict) -> str:
    """Return the learner-facing prompt without inventing missing content."""
    item_type = item.get("item_type")
    title = str(item.get("title") or "").strip()
    body = str(item.get("body") or "").strip()
    if item_type in ("word", "phrase"):
        return title
    return body or title


def estimate_skill_level(current_level: str, recent_results: list[bool],
                         min_samples: int = 10) -> tuple[str, float, int]:
    """Conservatively adjust one CEFR step using recent objective answers.

    Fewer than min_samples answers never change the level. Promotion requires
    >= 80% accuracy; demotion requires < 50%. Confidence is based on sample size.
    """
    current = level_index(current_level)
    results = [bool(value) for value in recent_results]
    count = len(results)
    if count < max(1, int(min_samples)):
        return LEVELS[current], 0.0, count
    accuracy = sum(results) / count
    if accuracy >= 0.80 and current < len(LEVELS) - 1:
        current += 1
    elif accuracy < 0.50 and current > 0:
        current -= 1
    confidence = min(100.0, count * 5.0)
    return LEVELS[current], round(confidence, 2), count


def _answer_variants(expected: str) -> list[str]:
    """Split explicitly listed accepted translations without splitting normal phrases."""
    import re
    import unicodedata

    parts = re.split(r"\s*(?:/|;|\||\n)\s*", str(expected or ""))
    variants = []
    for part in parts:
        value = unicodedata.normalize("NFKC", part).casefold().replace("ё", "е")
        value = re.sub(r"^[\s\W_]+|[\s\W_]+$", "", value, flags=re.UNICODE)
        value = re.sub(r"\s+", " ", value).strip()
        if value and value not in variants:
            variants.append(value)
    return variants


def answer_is_correct(answer: str, expected: str) -> bool:
    """Accept any explicitly listed translation variant, but never partial matches."""
    return bool(_answer_variants(answer)) and bool(
        set(_answer_variants(answer)) & set(_answer_variants(expected))
    )
