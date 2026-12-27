"""
Thin client for the xprostore.store reseller API
(https://xprostore.store/api-docs). Deliberately kept separate from the bot
code, same as db.py, so customer_bot.py / admin_bot.py / api_sync.py never
touch HTTP details directly.

Every call raises XProStoreError on anything that isn't a clean 2xx, with
the response body attached, so callers can decide what to tell the customer
and log a precise reason for the admin - never a silent failure.
"""
import logging
import requests

import config

log = logging.getLogger("xprostore_api")

TIMEOUT = 20  # seconds - a slow reseller API should never hang a bot handler


class XProStoreError(Exception):
    """Raised for any non-2xx response, a timeout, or a connection error.
    `status_code` is None for network-level failures (timeout/DNS/etc).
    `body` is the raw response text/JSON when available, useful to show the
    admin exactly why an order failed."""

    def __init__(self, message: str, status_code: int | None = None, body=None):
        super().__init__(message)
        self.status_code = status_code
        self.body = body


def _headers(extra: dict | None = None) -> dict:
    if not config.XPROSTORE_API_KEY:
        raise XProStoreError("XPROSTORE_API_KEY غير موجود في .env - لازم تحطه قبل ما تربط أي خدمة بالـ API.")
    headers = {"Authorization": f"Bearer {config.XPROSTORE_API_KEY}", "Accept": "application/json"}
    if extra:
        headers.update(extra)
    return headers


def _request(method: str, path: str, **kwargs) -> dict:
    url = f"{config.XPROSTORE_BASE_URL.rstrip('/')}/{path.lstrip('/')}"
    try:
        resp = requests.request(method, url, timeout=TIMEOUT, **kwargs)
    except requests.RequestException as e:
        log.error("xprostore API network error on %s %s: %s", method, path, e)
        raise XProStoreError(f"تعذر الوصول لـ xprostore API: {e}") from e

    if not resp.ok:
        body = _safe_body(resp)
        log.error("xprostore API error %s on %s %s: %s", resp.status_code, method, path, body)
        detail = _error_detail(body)
        message = f"xprostore API رجّع خطأ {resp.status_code}" + (f": {detail}" if detail else "")
        raise XProStoreError(message, status_code=resp.status_code, body=body)
    return _safe_body(resp)


def _error_detail(body) -> str:
    """Pulls a human-readable reason out of an error response body, e.g.
    {"message": "insufficient balance"} or {"error": "..."} - so the admin
    sees WHY it failed (out of xprostore balance? bad service id? duplicate
    order?), not just a bare status code."""
    if isinstance(body, dict):
        for key in ("message", "error", "error_message", "detail", "reason"):
            val = body.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
        # None of the expected keys matched - show the raw body instead of
        # nothing, so the actual reason is visible even if xprostore.store
        # names its error field something we didn't anticipate.
        try:
            import json
            return json.dumps(body, ensure_ascii=False)[:300]
        except Exception:
            return str(body)[:300]
    if isinstance(body, str):
        return body.strip()[:300]
    return ""


def _safe_body(resp):
    try:
        return resp.json()
    except ValueError:
        return resp.text


def get_wallet() -> dict:
    """GET /me/wallet - your resale balance at xprostore.store."""
    return _request("GET", "/me/wallet", headers=_headers())


def _services_from(body) -> list:
    if isinstance(body, dict):
        return body.get("data") or body.get("services") or []
    if isinstance(body, list):
        return body
    return []


_SERVICES_CACHE = {"at": 0.0, "items": [], "last_total": 0}
_SERVICES_CACHE_TTL = 20  # seconds - one sync pass calls this several times


def list_services() -> list:
    """GET /services - the FULL catalogue (cached for a few seconds). If the list
    suddenly comes back much shorter than the last one (an API hiccup on their
    side), it is fetched once more before being trusted."""
    import time
    now = time.time()
    if _SERVICES_CACHE["items"] and now - _SERVICES_CACHE["at"] < _SERVICES_CACHE_TTL:
        return list(_SERVICES_CACHE["items"])
    last = _SERVICES_CACHE["last_total"]
    result = _fetch_all_services()
    if last >= 5 and len(result) < 0.7 * last:
        time.sleep(3)
        again = _fetch_all_services()
        if len(again) > len(result):
            result = again
    # decays 10% per pass, so a real shrink is accepted after a few passes
    _SERVICES_CACHE["last_total"] = max(len(result), int(last * 0.9))
    _SERVICES_CACHE["at"], _SERVICES_CACHE["items"] = now, result
    return list(result)


LAST_FETCH_INFO = {"requests": [], "declared_total": None, "envelope_keys": [], "incomplete": False}


def _declared_total(body):
    """The catalogue size the API itself announces (meta.total etc.), if it does."""
    if isinstance(body, dict):
        for holder in (body, body.get("meta"), body.get("pagination"), body.get("paging")):
            if isinstance(holder, dict):
                for k in ("total", "total_count", "totalItems", "total_items"):
                    v = holder.get(k)
                    if isinstance(v, int) and not isinstance(v, bool):
                        return v
    return None


def _next_cursor(body):
    if isinstance(body, dict):
        for holder in (body, body.get("meta"), body.get("pagination"), body.get("links")):
            if isinstance(holder, dict):
                for k in ("next_cursor", "nextCursor"):
                    v = holder.get(k)
                    if isinstance(v, str) and v:
                        return v
    return None


def _fetch_all_services() -> list:
    """The paging logic: one request per page until nothing new shows up.

    The endpoint returns only part of the catalogue per request (50 at a
    time), so a single call silently missed most services. This collects
    every page: it probes bigger page sizes, follows a next-cursor if the
    API sends one, then walks `page=2,3,...` until a page brings nothing new.
    What each request returned is kept in LAST_FETCH_INFO (shown by the
    admin bot's diagnostics), and if the API announces a total that we did
    not reach, the list is flagged incomplete.

    If the first request fails the error propagates as before. If a *later*
    page fails for a transient reason (network / 5xx / 429) it also raises
    instead of returning a partial list - the catalogue watch would otherwise
    report every missing service as "removed". Only 4xx 'bad/unsupported
    parameter' answers are treated as "no more pages"."""
    seen = {}
    info = {"requests": [], "declared_total": None, "envelope_keys": [], "incomplete": False}

    def add(items) -> int:
        new = 0
        for s in items:
            if not isinstance(s, dict):
                continue
            sid = str(s.get("id") or s.get("service_id") or "")
            if sid and sid not in seen:
                seen[sid] = s
                new += 1
        return new

    def fetch(params):
        try:
            body = _request("GET", "/services", headers=_headers(), params=params)
        except XProStoreError as e:
            if e.status_code in (400, 404, 405, 422):
                info["requests"].append((params or "-", f"HTTP {e.status_code}", 0))
                return None, None  # parameter/page not supported -> stop there
            raise
        items = _services_from(body)
        info["requests"].append((params or "-", len(items or []), None))
        return items, body

    # the first request must succeed - any error here propagates
    body = _request("GET", "/services", headers=_headers())
    first = _services_from(body)
    info["requests"].append(("-", len(first or []), add(first or [])))
    info["declared_total"] = _declared_total(body)
    info["envelope_keys"] = list(body.keys()) if isinstance(body, dict) else []

    def record(params, items):
        if items is None:  # the request was rejected; fetch() already noted why
            return 0
        n = add(items) if items else 0
        info["requests"][-1] = (params, len(items or []), n)
        return n

    for params in ({"limit": 500}, {"per_page": 500}):
        items, _ = fetch(params)
        record(params, items)

    cursor = _next_cursor(body)
    for _ in range(60):
        if not cursor:
            break
        params = {"cursor": cursor}
        items, nbody = fetch(params)
        if not items or record(params, items) == 0:
            break
        cursor = _next_cursor(nbody)

    page = 2
    while page <= 60:
        params = {"page": page}
        items, _ = fetch(params)
        if not items or record(params, items) == 0:
            break
        page += 1

    if info["declared_total"] is not None and len(seen) < info["declared_total"]:
        info["incomplete"] = True
    LAST_FETCH_INFO.clear()
    LAST_FETCH_INFO.update(info)
    return list(seen.values())


def build_custom_field_values(service_id, value, preferred_key: str = ""):
    """What a customer typed (email / link) in the shape xprostore validates:

        {"A": {"key": "A", "label_ar": "...", "label_en": "...", "value": "x@y.com"}}

    The key and both labels come from the service's own declared custom field
    (GET /services -> custom_fields), so they are always the exact ones that
    service expects. A bare {"email": "..."} is rejected with 422
    (custom_field_values.<key>.key/label_ar/label_en/value required).
    Returns None when the service declares no usable field (caller falls back
    to the old simple form)."""
    for s in list_services():
        if str(s.get("id") or s.get("service_id")) != str(service_id):
            continue
        fields = [f for f in (s.get("custom_fields") or []) if isinstance(f, dict) and f.get("key")]
        if not fields:
            return None
        f = next((f for f in fields if f["key"] == preferred_key), None) or fields[0]
        key = str(f["key"])
        return {key: {"key": key, "label_ar": f.get("labelAr") or "", "label_en": f.get("labelEn") or "",
                      "value": value}}
    return None


def create_order(service_id: str, quantity: int, idempotency_key: str, client_reference: str | None = None,
                  custom_field_values: dict | None = None, **extra_fields) -> dict:
    """POST /orders - places a real order at xprostore.store, matching the
    exact request shape confirmed by xprostore.store support:

        {"service_id": "...", "quantity": 1,
         "custom_field_values": {"email": "..."},
         "client_reference": "order-2026-08-24-001"}

    idempotency_key MUST be stable per local order (e.g. f"order-{order_id}")
    and MUST be reused as-is on any retry of the *same* local order, never
    regenerated - that's what stops a retried/duplicated call from being
    billed twice.

    client_reference is our own order id, sent so it's visible on their
    side too - makes it far easier to point support at a specific order
    ("client_reference: order-42") instead of just an xprostore order id.

    custom_field_values holds anything a specific service needs from the
    customer (e.g. {"email": "..."} for Canva-style services that need an
    email up front) - nested under this key, not top-level, per their
    confirmed format."""
    payload = {"service_id": str(service_id), "quantity": quantity, **extra_fields}
    if client_reference:
        payload["client_reference"] = client_reference
    if custom_field_values:
        payload["custom_field_values"] = custom_field_values
    return _request(
        "POST", "/orders",
        headers=_headers({"Idempotency-Key": idempotency_key}),
        json=payload,
    )


def get_order(api_order_id: str) -> dict:
    """GET /orders/{id} - status of a previously placed order. NOTE: the exact
    path/field names for status-checking weren't in the examples shared (the
    full docs page needs a login), so this follows the same REST convention
    as the other endpoints. If your account's docs show a different path,
    update ORDER_STATUS_PATH below and nothing else needs to change."""
    return _request("GET", f"/orders/{api_order_id}", headers=_headers())


# Field names commonly used by reseller panels for "here's the actual
# account/code the customer paid for". "delivered_items" is xprostore.store's
# real field name (confirmed from a live order response); the rest are kept
# as fallbacks in case a different service type on their panel uses another
# shape.
_DELIVERY_FIELDS = ("delivered_items", "delivered_content", "account", "credentials", "content")

# Internal/business fields that must NEVER be shown to a customer even if
# they end up inside whatever dict we're scanning - your cost price, your
# xprostore wallet balance, and their internal order bookkeeping are none of
# the customer's business.
_NEVER_SHOW = {"price_amount", "price_currency_code", "balance_after", "have_discount",
               "order_id", "order_number", "status", "created_at", "quantity", "service_id"}


def extract_delivered_content(resp: dict):
    """Looks for the delivered account/code inside a create_order or
    get_order response. Returns a string to show the customer, or None if
    the order is genuinely still processing (nothing to deliver yet).

    Deliberately narrow: only ever returns the specific delivery field's
    content, never a generic dump of the surrounding order object - that
    object carries your cost price and wallet balance, which must never
    reach a customer."""
    if not isinstance(resp, dict):
        return None
    # Some responses nest everything under "data" or "result" - look one
    # level in for the same field names, but still only ever extract the
    # named delivery field, never the wrapper object itself.
    candidates = [resp]
    for wrapper_key in ("data", "result"):
        wrapped = resp.get(wrapper_key)
        if isinstance(wrapped, dict):
            candidates.append(wrapped)

    for obj in candidates:
        for key in _DELIVERY_FIELDS:
            if key in _NEVER_SHOW:
                continue
            val = obj.get(key)
            if val is None:
                continue
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, list) and val:
                # e.g. delivered_items: ["email|password|..."] - one or more
                # accounts, shown one per line exactly as issued.
                items = [str(x).strip() for x in val if str(x).strip()]
                if items:
                    return "\n".join(items)
            if isinstance(val, dict):
                # e.g. {"email": "...", "password": "..."} - a single
                # structured account, not the order wrapper.
                parts = [f"{k}: {v}" for k, v in val.items()
                         if k not in _NEVER_SHOW and v not in (None, "")]
                if parts:
                    return "\n".join(parts)
    return None
