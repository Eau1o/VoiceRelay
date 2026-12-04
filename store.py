from datetime import datetime, timedelta, timezone


def week_start(now=None):
    now = now or datetime.now(timezone.utc)
    start = now.replace(hour=7, minute=0, second=0, microsecond=0)
    start -= timedelta(days=start.weekday())
    return start if start <= now else start - timedelta(days=7)
