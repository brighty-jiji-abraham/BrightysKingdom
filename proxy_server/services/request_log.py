"""
Per-service call history for the admin UI.

Every request that lands on a backend route (/app1, /ollama, /crawler, ...) is
noted here once its response is ready: who called, what, which backend
answered, the status, how long it took, and why it failed if it did. The admin
panel's Call History page reads it through GET /admin/services/requests.

In memory only, like the tunnel's request log, so it resets with the process.
The durable record is the proxy log. Bounded per service on both counts - a
busy route cannot push a quiet one's history out, and nothing grows without
limit.

Two things are deliberately never stored:
  * query strings - they routinely carry keys and tokens;
  * the secret part of a PUBLIC_ROUTES path - /crawler/mc/<token> is recorded
    as /crawler/mc/*** because the token IS the credential there.
"""

import collections
import os
import threading
import time

#: Requests kept per service.
LOG_SIZE = int(os.getenv("SERVICE_REQUEST_LOG_SIZE", "200"))

#: Minutes of per-minute traffic kept for the chart.
WINDOW_MINUTES = int(os.getenv("SERVICE_TRAFFIC_WINDOW_MINUTES", "60"))


class RequestLog:
    def __init__(self, size=LOG_SIZE, window_minutes=WINDOW_MINUTES):
        self.size = size
        self.window_minutes = window_minutes
        # gevent monkey-patches threading, so this is a greenlet-aware lock.
        self._lock = threading.Lock()
        self._recent = {}    # route -> deque of entries, oldest first
        self._traffic = {}   # route -> OrderedDict(minute -> bucket)
        self._totals = {}    # route -> {"count", "errors", "last_at"}

    # --- writing ---------------------------------------------------------

    def record(self, route, entry):
        """Note one finished request against ``route``."""
        now = entry.get("at") or time.time()
        failed = bool(entry.get("error")) or (entry.get("status") or 0) >= 400
        minute = int(now // 60) * 60

        with self._lock:
            recent = self._recent.get(route)
            if recent is None:
                recent = self._recent[route] = collections.deque(maxlen=self.size)
            recent.append(dict(entry, route=route))

            traffic = self._traffic.setdefault(route, collections.OrderedDict())
            bucket = traffic.get(minute)
            if bucket is None:
                bucket = traffic[minute] = {"count": 0, "errors": 0, "ms": 0}
            bucket["count"] += 1
            bucket["ms"] += entry.get("ms") or 0
            if failed:
                bucket["errors"] += 1

            cutoff = minute - self.window_minutes * 60
            for old in [m for m in traffic if m < cutoff]:
                del traffic[old]

            totals = self._totals.setdefault(
                route, {"count": 0, "errors": 0, "last_at": None})
            totals["count"] += 1
            totals["errors"] += 1 if failed else 0
            totals["last_at"] = now

    def clear(self, route=None):
        with self._lock:
            if route is None:
                self._recent.clear()
                self._traffic.clear()
                self._totals.clear()
            else:
                self._recent.pop(route, None)
                self._traffic.pop(route, None)
                self._totals.pop(route, None)

    # --- reading ---------------------------------------------------------

    def _series(self, routes):
        """Per-minute counts across ``routes``, zero-filled over the window.

        Zero-filled on purpose: a quiet minute must read as a zero bar, not a
        gap, or the chart implies traffic it never saw.
        """
        now_minute = int(time.time() // 60) * 60
        series = []
        for i in range(self.window_minutes - 1, -1, -1):
            minute = now_minute - i * 60
            count = errors = ms = 0
            for r in routes:
                b = self._traffic.get(r, {}).get(minute)
                if b:
                    count += b["count"]
                    errors += b["errors"]
                    ms += b["ms"]
            series.append({
                "minute": minute,
                "count": count,
                "errors": errors,
                "avg_ms": int(ms / count) if count else 0,
            })
        return series

    def services(self, known_routes, names):
        """One row per service: lifetime and last-hour counts, last call."""
        with self._lock:
            routes = list(dict.fromkeys(list(known_routes) + list(self._totals)))
            rows = []
            for r in routes:
                t = self._totals.get(r, {})
                series = self._series([r])
                rows.append({
                    "route": r,
                    "name": names.get(r) or r.strip("/").title(),
                    "configured": r in known_routes,
                    "total": t.get("count", 0),
                    "total_errors": t.get("errors", 0),
                    "last_hour": sum(b["count"] for b in series),
                    "last_hour_errors": sum(b["errors"] for b in series),
                    "last_at": t.get("last_at"),
                })
            return rows

    def activity(self, route=None, limit=100, errors_only=False):
        """Newest-first requests and the traffic series, for one route or all."""
        limit = max(1, min(int(limit), self.size * 10))
        with self._lock:
            routes = [route] if route else list(self._recent)
            entries = []
            for r in routes:
                entries.extend(self._recent.get(r, ()))
            if errors_only:
                entries = [
                    e for e in entries
                    if e.get("error") or (e.get("status") or 0) >= 400
                ]
            entries.sort(key=lambda e: e["at"], reverse=True)
            return {
                "route": route,
                "requests": entries[:limit],
                "traffic": self._series(routes),
                "window_minutes": self.window_minutes,
                "capacity": self.size,
            }


#: The process-wide log. One per proxy process, like proxy_core.
request_log = RequestLog()


# --- helpers used by the after_request hook --------------------------------

def match_route(path, backend_routes):
    """The backend route prefix ``path`` belongs to, or None.

    Longest prefix wins, matching LoadBalancer._find_route_prefix so the log
    files a request under the same service that actually served it.
    """
    matches = [p for p in backend_routes if path.startswith(p)]
    return max(matches, key=len) if matches else None


def redact_path(path, public_routes):
    """Hide the secret tail of a PUBLIC_ROUTES path.

    Those routes have no API key; whatever follows the prefix (a webhook
    token) is the credential, so it must not land in a page anyone with the
    admin key can scroll through.
    """
    for prefix in public_routes:
        if path.startswith(prefix + "/") and len(path) > len(prefix) + 1:
            return prefix + "/***"
    return path


def client_of(req):
    """Best guess at the original caller, through nginx and the tunnel."""
    forwarded = req.headers.get("X-Forwarded-For", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return req.headers.get("X-Real-IP") or req.remote_addr
