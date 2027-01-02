"""Blue Archive student-name lookup for Discord display-name roleplay."""
import asyncio
import time
import unicodedata

STUDENT_API = "https://ba.joexyz.online/api/v1/students"
CACHE_SECONDS = 6 * 60 * 60

_students = None
_cache_until = 0.0
_retry_after = 0.0
_load_lock = asyncio.Lock()


def _normalize(value):
    """Normalize names across case, spacing, punctuation, and Unicode forms."""
    value = unicodedata.normalize("NFKC", str(value or "")).casefold()
    return "".join(char for char in value if char.isalnum())


async def load_students(session):
    """Fetch the playable roster; retain a last-known-good cache on API errors."""
    global _students, _cache_until, _retry_after
    now = time.monotonic()
    if _students is not None and now < _cache_until:
        return _students
    if _students is None and now < _retry_after:
        return {}

    async with _load_lock:
        now = time.monotonic()
        if _students is not None and now < _cache_until:
            return _students
        if _students is None and now < _retry_after:
            return {}
        try:
            async with session.get(STUDENT_API, params={"limit": 500}, timeout=10) as response:
                response.raise_for_status()
                payload = await response.json()
            rows = payload.get("data", []) if isinstance(payload, dict) else payload
            if not isinstance(rows, list):
                raise ValueError("student API returned an unexpected roster format")

            roster = {}
            for row in rows:
                if not isinstance(row, dict):
                    continue
                student_id = str(row.get("id") or "")
                name = str(row.get("name") or "").strip()
                if not student_id or not name:
                    continue
                aliases = {name}
                tags = row.get("searchTags", [])
                if isinstance(tags, list):
                    aliases.update(str(tag).strip() for tag in tags if str(tag).strip())
                roster[student_id] = {
                    "id": student_id,
                    "name": name,
                    "school": str(row.get("school") or ""),
                    "club": str(row.get("club") or ""),
                    "aliases": {_normalize(alias) for alias in aliases if _normalize(alias)},
                }

            if not roster:
                raise ValueError("student API returned an empty roster")
            _students = roster
            _cache_until = time.monotonic() + CACHE_SECONDS
            print(f"Blue Archive student roster loaded: {len(roster)} students")
        except Exception as error:
            print("Blue Archive student roster lookup failed:", repr(error))
            _retry_after = time.monotonic() + 60
            _cache_until = time.monotonic() + 60 if _students is not None else 0

    return _students or {}


def match_student(roster, display_name):
    """Return a student only when the normalized display name maps uniquely."""
    normalized = _normalize(display_name)
    if not normalized:
        return None
    matches = [
        student for student in roster.values()
        if normalized in student["aliases"]
    ]
    return matches[0] if len(matches) == 1 else None
