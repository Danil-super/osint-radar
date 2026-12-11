"""Publication dates are evidence, not proof of authenticity."""
from datetime import date, datetime, timezone

STALE_AFTER_DAYS = 90


def publication_age(published: str, today: date | None = None) -> dict:
    if today is None:
        today = datetime.now(timezone.utc).date()
    if not published:
        return {'status': 'unknown', 'age_days': None}
    try:
        age = (today - date.fromisoformat(published)).days
    except (ValueError, TypeError):
        return {'status': 'invalid', 'age_days': None}
    return {'status': 'future' if age < 0 else 'stale' if age > STALE_AFTER_DAYS else 'recent',
            'age_days': age}
