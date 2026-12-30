"""Aggregate receipts only. Manager holds its lock for all access."""
from collections import deque
from datetime import datetime, timezone
from time import time


def utc(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat().replace('+00:00', 'Z')


class LiveHour:
    def __init__(self):
        self.events = deque(maxlen=16384)
        self.last = None

    def _now(self):
        now = time()
        if self.last is not None and now < self.last:
            self.events.clear()
        self.last = now
        while self.events and self.events[0][0] <= now - 3600:
            self.events.popleft()
        return now

    def note(self, accepted):
        self.events.append((self._now(), bool(accepted)))

    def report(self):
        now = self._now()
        minutes = {}
        for stamp, ok in self.events:
            key = int(stamp // 60) * 60
            if key not in minutes:
                minutes[key] = dict(at=utc(key), accepted=0, incomplete=0, attempts=0)
            minutes[key]['attempts'] += 1
            minutes[key]['accepted' if ok else 'incomplete'] += 1
        accepted = sum(m['accepted'] for m in minutes.values())
        return dict(now=utc(now), hours=1, bucket_seconds=60, buckets=list(minutes.values()),
                    accepted=accepted, attempts=len(self.events), incomplete=len(self.events)-accepted)