# SPDX-License-Identifier: GPL-3.0-or-later
"""Detect likely duplicate project titles before allocating a workspace."""
from __future__ import annotations

import re
import unicodedata


def _words(title):
    title = unicodedata.normalize("NFKC", title).casefold()
    return " ".join(re.findall(r"[^\W_]+", title))


_MILESTONE = re.compile(r"第?(?:(?<![a-z])v(?:er(?:sion)?)?\s*\d+|[0-9一二三四五六七八九十]+版)|"
                        r"交接|接手|续作|修订|本地接管|\b(?:handoff|handover|revision)\b")


def _titles(title):
    # Subtitle and milestone changes are typical reasons for accidentally reopening a work.
    heading = re.split(r"[·｜|：:—]|\s+-\s+", title, maxsplit=1)[0]
    stem = _MILESTONE.split(_words(heading), maxsplit=1)[0].strip()
    keys = {stem, _words(title)} - {""}
    # A bilingual heading such as "城市 City" can be searched by either title.
    if re.search(r"[\u3400-\u9fff]", stem) and re.search("[a-z]", stem):
        keys.update(re.findall(r"[\u3400-\u9fff]{2,}|[a-z]{3,}", stem))
    return keys


def check_creation(db, name, distinct_from):
    """Suggest relevant works without guessing a chat identity or granting any rights."""
    keys = _titles(name)
    matches = {}
    words = _words(name)
    milestone = bool(_MILESTONE.search(words))
    for row in db.execute("SELECT name,project_id FROM projects"):
        known = _titles(row["name"])
        if (keys & known or name.strip().casefold() == row["project_id"]
                or (milestone and any(len(k) >= 2 and k in words for k in known))):
            matches[row["project_id"]] = row["name"]
    if distinct_from is not None:
        if distinct_from in matches:
            return None
        return {"ok": False, "error": {"code": "INVALID_PROJECT_REFERENCE",
                "message": "Use distinct_from only for an explicitly separate work matching a listed candidate."}}
    if not matches:
        if milestone:
            return {"ok": False, "error": {"code": "PROJECT_TITLE_REQUIRED", "recoverable": True,
                    "suggested_action": "blender_projects_list",
                    "message": "This looks like a milestone or handoff. No project was created. Look up the original "
                               "work by title, ID or filename. For a new work provide its stable title without a "
                               "version or handoff label."}}
        return None
    candidates = [{"project_id": pid, "name": label, "in_use": bool(db.execute(
        """SELECT 1 FROM project_sessions JOIN sessions USING(session_id)
           WHERE project_id=? AND status='ACTIVE' LIMIT 1""", (pid,)).fetchone())}
        for pid, label in sorted(matches.items())]
    return {"ok": False, "error": {"code": "PROJECT_SELECTION_REQUIRED", "recoverable": True,
            "suggested_action": "blender_project_read",
            "message": "No project or session created. Read the candidates. Reuse your own writer for versions, "
                       "instances and notes, or use blender_project_checkout after release. Do not rename to retry. "
                       "Only for an intentionally separate work use blender_project_create with distinct_from."},
            "candidates": candidates}
