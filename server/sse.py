"""Thread-safe Server-Sent Events (SSE) broker with connection limits and clean backpressure."""

from __future__ import annotations

import json
import queue
import threading
from collections import defaultdict
from typing import Any

MAX_GLOBAL_SSE = 250
MAX_PER_IP_SSE = 8


class EventBroker:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._subscribers: dict[queue.Queue[str | None], str] = {}
        self._ip_counts: dict[str, int] = defaultdict(int)

    def subscribe(self, client_ip: str = "unknown") -> queue.Queue[str | None] | None:
        q: queue.Queue[str | None] = queue.Queue(maxsize=120)
        with self._lock:
            if len(self._subscribers) >= MAX_GLOBAL_SSE:
                return None
            if self._ip_counts[client_ip] >= MAX_PER_IP_SSE:
                return None
            self._subscribers[q] = client_ip
            self._ip_counts[client_ip] += 1
        return q

    def unsubscribe(self, q: queue.Queue[str | None]) -> None:
        with self._lock:
            ip = self._subscribers.pop(q, None)
            if ip is not None:
                self._ip_counts[ip] -= 1
                if self._ip_counts[ip] <= 0:
                    del self._ip_counts[ip]

    def publish(self, event_type: str, data: dict[str, Any]) -> None:
        payload = f"event: {event_type}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"
        with self._lock:
            dead: list[queue.Queue[str | None]] = []
            for q in self._subscribers:
                try:
                    q.put_nowait(payload)
                except queue.Full:
                    dead.append(q)
            for q in dead:
                ip = self._subscribers.pop(q, None)
                if ip is not None:
                    self._ip_counts[ip] -= 1
                    if self._ip_counts[ip] <= 0:
                        del self._ip_counts[ip]
                # Signal the stuck SSE handler thread to exit cleanly
                try:
                    q.get_nowait()
                    q.put_nowait(None)
                except Exception:
                    pass

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)
