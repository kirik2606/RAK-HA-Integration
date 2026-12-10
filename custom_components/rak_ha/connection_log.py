"""Bounded in-memory, redacted connection diagnostics. No protocol payloads."""
from collections import deque
from datetime import datetime, timezone
from itertools import count
import json
from time import monotonic

from aiohttp import web
from homeassistant.components.http import HomeAssistantView, require_admin

from . import GATEWAY_RUNTIME

LOG_PATH = "/api/rak_ha/connection_logs"
MAX_EVENTS = 2000


class ConnectionLog:
    def __init__(self):
        self.events = deque(maxlen=MAX_EVENTS)
        self.sequence = count(1)
        self.started_at = datetime.now(timezone.utc).isoformat()

    def begin(self, request, cloud):
        attempt = next(self.sequence)
        start = monotonic()
        # Values are closed enums and booleans. Never store URL, IP, header
        # values, client/vehicle identifiers or raw exception messages.
        route = ("cloud" if cloud else "forwarded" if any(
            key in request.headers for key in ("X-Forwarded-For", "X-Forwarded-Proto", "X-Forwarded-Host", "Forwarded"))
            else "direct")
        scheme = request.scheme if request.scheme in ("http", "https") else "other"
        def record(stage, result):
            self.events.append({"utc": datetime.now(timezone.utc).isoformat(),
                                "attempt": attempt, "elapsed_ms": int((monotonic() - start) * 1000),
                                "route": route, "scheme": scheme, "stage": stage, "result": result})
        record("http_request", "received")
        return record

    def snapshot(self):
        return {"format": 2, "started_at": self.started_at, "capacity": MAX_EVENTS,
                "events": list(self.events)}


class DownloadConnectionLogView(HomeAssistantView):
    url = LOG_PATH
    name = "api:rak_ha:connection_logs"
    requires_auth = True
    cors_allowed = False

    @require_admin
    async def get(self, request):
        from homeassistant.components.http import KEY_HASS
        gateway = request.app[KEY_HASS].data.get(GATEWAY_RUNTIME)
        if gateway is None:
            return web.Response(status=503)
        snapshot = gateway.connection_log.snapshot()
        snapshot["listener"] = {"port": gateway.listener.port, "available": bool(gateway.listener.origin()),
                                "failure": gateway.listener.failure}
        return web.Response(text=json.dumps(snapshot, indent=2),
                            content_type="application/json",
                            headers={"Content-Disposition": 'attachment; filename="rak-ha-connection-logs.json"',
                                     "Cache-Control": "no-store", "Referrer-Policy": "no-referrer"})
