"""Read balance only from DeepSeek. Never forward credentials on redirect."""
import json
import sqlite3
from decimal import Decimal, InvalidOperation
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def balance(payload):
    for row in payload.get("balance_infos", []):
        symbol = {"CNY": "¥", "USD": "$"}.get(row.get("currency"))
        try:
            value = Decimal(str(row.get("total_balance")))
        except InvalidOperation:
            continue
        if symbol and value.is_finite():
            return f"{symbol}{value:,.2f}"
    return "—"


def fetch_usage(settings):
    base = str(settings.get("url", "")).strip().rstrip("/")
    token = str(settings.get("token") or "").strip()
    if not token or base not in ("https://api.deepseek.com", "https://api.deepseek.com/v1"):
        return None
    request = Request("https://api.deepseek.com/user/balance",
                      headers={"Authorization": "Bearer " + token, "Accept": "application/json"})
    amount = "—"
    try:
        with build_opener(NoRedirect()).open(request, timeout=5) as response:
            amount = balance(json.loads(response.read(65536)))
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    try:
        from skydive_agent.deepseek_usage import totals
        requests, tokens = totals(token)
    except (ImportError, OSError, sqlite3.Error):
        return amount, "—", "—"
    return amount, f"{requests:,}", f"{tokens:,}"
