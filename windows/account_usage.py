"""Read-only, same-origin usage snapshot for the Windows conversation panel."""
import json
import math
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def snapshot(payload):
    data = payload.get("data", payload)
    today = (data.get("usage") or data).get("today") or {}

    def number(value, currency=False):
        if type(value) not in (float, int, str):
            return "—"
        try:
            n = float(value)
        except (ValueError, OverflowError):
            return "—"
        if not math.isfinite(n):
            return "—"
        if currency:
            return f"${n:,.2f}"
        if n >= 1e8:
            return f"{n/1e8:.2f}亿"
        if n >= 1e5:
            return f"{n/1e4:.1f}万"
        return f"{n:,.0f}"

    return (number(data.get("balance"), True), number(today.get("requests")),
            number(today.get("total_tokens")))


def fetch_usage(settings):
    base = urlsplit(str(settings.get("url", "")).strip())
    token = str(settings.get("token") or "").strip()
    if (not token or base.scheme != "https" or not base.hostname or base.username is not None
            or base.query or base.fragment):
        return None
    prefix = base.path.rstrip("/")
    if not prefix.endswith("/v1"):
        prefix += "/v1"
    url = base._replace(path=prefix + "/usage").geturl()
    request = Request(url, headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
    with build_opener(NoRedirect()).open(request, timeout=5) as response:
        return snapshot(json.loads(response.read(524288)))
