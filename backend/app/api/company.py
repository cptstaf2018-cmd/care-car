"""Company integration (Baghdad Future AI HQ) — see COMPANY_INTEGRATION.md.

Read-only, platform-level data: counts and centers' subscription state. No car owners' names,
phone numbers or plates ever leave through here.

Keys: COMPANY_API_KEYS = "keyId:sha256hex:scope|scope;…". Only hashes live in this app;
the plain tokens ("bfai_carecar_<random>") are held by the company.
"""
import hashlib
import hmac
import json
import logging
import os
import re
import time
import uuid
from datetime import date, datetime, timedelta, timezone

import httpx
from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from sqlalchemy import func, text
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.models import Car, Debt, Invoice, Tenant, User
from app.models.message_log import MessageLog

log = logging.getLogger("company-api")
router = APIRouter(prefix="/company/v1", include_in_schema=False)

RATE_LIMIT_PER_MINUTE = 60
MAX_PAGE = 100
_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
_TOKEN_APP = re.compile(r"^bfai_([a-z0-9-]+)_")
_hits: dict[str, tuple[float, int]] = {}


class CompanyError(Exception):
    def __init__(self, status: int, code: str, message: str):
        self.status, self.code, self.message = status, code, message


def ok(data, status: int = 200) -> JSONResponse:
    return JSONResponse({"ok": True, "data": data}, status_code=status, headers={"Cache-Control": "no-store"})


def error(status: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(
        {"ok": False, "error": {"code": code, "message": message}},
        status_code=status,
        headers={"Cache-Control": "no-store"},
    )


def sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def parse_keys(raw: str | None) -> list[dict]:
    """Malformed entries are skipped (and logged) so one typo can't open or break the API."""
    keys = []
    for entry in (e.strip() for e in (raw or "").split(";")):
        if not entry:
            continue
        # Scopes contain ":" themselves (status:read), so only the first two colons separate fields.
        parts = entry.split(":", 2)
        if len(parts) < 2 or not parts[0] or not _SHA256_HEX.match(parts[1].lower()):
            log.error("ignoring malformed company key entry %s", parts[0] or "?")
            continue
        scopes = parts[2] if len(parts) == 3 else ""
        keys.append({"key_id": parts[0], "hash": parts[1].lower(), "scopes": {s for s in scopes.split("|") if s}})
    return keys


def _has_scope(scopes: set[str], scope: str) -> bool:
    """revenue:read is the totals-only alias of finance:read."""
    return scope in scopes or (scope == "revenue:read" and "finance:read" in scopes)


def _rate_limited(key_id: str, now: float) -> bool:
    start, count = _hits.get(key_id, (now, 0))
    if now - start >= 60:
        start, count = now, 0
    _hits[key_id] = (start, count + 1)
    return count + 1 > RATE_LIMIT_PER_MINUTE


def authenticate(request: Request, scope: str, now: float | None = None) -> str:
    """401: no token or unknown token. 403: another app's token, or a missing scope."""
    app_id = os.getenv("COMPANY_APP_ID")
    keys = parse_keys(os.getenv("COMPANY_API_KEYS"))
    if not app_id or not keys:
        raise CompanyError(503, "not_configured", "Company integration is not configured.")

    header = request.headers.get("authorization", "")
    token = header[7:].strip() if header.startswith("Bearer ") else ""
    if not token:
        raise CompanyError(401, "unauthorized", "Missing bearer token.")

    token_app = _TOKEN_APP.match(token)
    if token_app and token_app.group(1) != app_id:
        raise CompanyError(403, "wrong_app", "This token belongs to another app.")

    presented = sha256_hex(token)
    match = None
    for key in keys:  # compare every hash so timing reveals nothing about which matched
        if hmac.compare_digest(presented, key["hash"]) and match is None:
            match = key
    if match is None:
        raise CompanyError(401, "unauthorized", "Invalid token.")
    if not _has_scope(match["scopes"], scope):
        raise CompanyError(403, "forbidden", f"Token lacks the {scope} scope.")
    if _rate_limited(match["key_id"], time.monotonic() if now is None else now):
        raise CompanyError(429, "rate_limited", "Too many requests. Limit is 60 per minute.")

    log.info("company call key=%s scope=%s path=%s", match["key_id"], scope, request.url.path)
    return match["key_id"]


def _parse_date(raw: str | None) -> datetime | None:
    if not raw:
        return None
    return datetime.fromisoformat(raw.replace("Z", "+00:00")).replace(tzinfo=None)


def read_period(request: Request) -> tuple[datetime, datetime]:
    """?from=&to= as ISO dates; defaults to the last 30 days."""
    try:
        to = _parse_date(request.query_params.get("to")) or datetime.utcnow()
        frm = _parse_date(request.query_params.get("from")) or to - timedelta(days=30)
    except ValueError:
        raise CompanyError(400, "bad_request", "from/to must be ISO dates with from <= to.")
    if frm > to:
        raise CompanyError(400, "bad_request", "from/to must be ISO dates with from <= to.")
    return frm, to


def read_since(request: Request) -> datetime:
    try:
        return _parse_date(request.query_params.get("since")) or datetime.utcnow() - timedelta(days=7)
    except ValueError:
        raise CompanyError(400, "bad_request", "since must be an ISO date.")


def read_page(request: Request) -> tuple[int, int]:
    def num(name: str, default: int) -> int:
        try:
            return int(request.query_params.get(name) or default)
        except ValueError:
            return default
    return min(max(num("limit", 50), 1), MAX_PAGE), max(num("cursor", 0), 0)


def next_cursor(offset: int, limit: int, returned: int) -> str | None:
    return str(offset + limit) if returned == limit else None


def _iso(value) -> str | None:
    return value.isoformat() if value else None


def subscription_state(t: Tenant, today: date) -> str:
    if not t.is_active:
        return "suspended"
    if t.subscription_ends_at:
        return "active" if t.subscription_ends_at >= today else "expired"
    if t.trial_ends_at:
        return "trialing" if t.trial_ends_at >= datetime.utcnow() else "trial_expired"
    return "none"


def _run(fn):
    """Database details never reach the caller."""
    try:
        return ok(fn())
    except CompanyError as e:
        return error(e.status, e.code, e.message)
    except Exception:
        log.exception("company query failed")
        return error(500, "internal", "The request could not be completed.")


@router.get("/health")
def health():
    """Public. No data and no database details: uptime only."""
    return JSONResponse(
        {
            "ok": True,
            "app": os.getenv("COMPANY_APP_ID", "carecar"),
            "version": (os.getenv("RENDER_GIT_COMMIT") or "")[:7] or None,
            "time": datetime.now(timezone.utc).isoformat(),
        },
        headers={"Cache-Control": "no-store"},
    )


# Auth failures become the contract's envelope rather than FastAPI's default error shape.
def _guard(scope: str, request: Request):
    try:
        return authenticate(request, scope), None
    except CompanyError as e:
        return None, error(e.status, e.code, e.message)


@router.get("/status")
def status(request: Request, db: Session = Depends(get_db)):
    _, denied = _guard("status:read", request)
    if denied:
        return denied

    def query():
        db.execute(text("SELECT 1"))
        day_ago = datetime.utcnow() - timedelta(days=1)
        by_status = dict(
            db.query(MessageLog.status, func.count(MessageLog.id))
            .filter(MessageLog.sent_at >= day_ago)
            .group_by(MessageLog.status)
            .all()
        )
        last_reminder = db.query(func.max(MessageLog.sent_at)).scalar()
        return {
            "db": "up",
            "scheduler": {
                "enabled": os.getenv("START_SCHEDULER", "true").lower() == "true",
                "lastReminderAt": _iso(last_reminder),
            },
            "whatsapp": {
                "providerConfigured": bool(os.getenv("EVOLUTION_API_URL") and os.getenv("EVOLUTION_API_KEY")),
                "messagesLast24hByStatus": by_status,
            },
            "version": (os.getenv("RENDER_GIT_COMMIT") or "")[:7] or None,
        }
    return _run(query)


@router.get("/stats")
def stats(request: Request, db: Session = Depends(get_db)):
    _, denied = _guard("stats:read", request)
    if denied:
        return denied

    def query():
        frm, to = read_period(request)
        today = date.today()
        tenants = db.query(Tenant).all()
        states: dict[str, int] = {}
        for t in tenants:
            s = subscription_state(t, today)
            states[s] = states.get(s, 0) + 1

        def count(model, *conds):
            return db.query(func.count(model.id)).filter(*conds).scalar() or 0

        return {
            "period": {"from": frm.isoformat(), "to": to.isoformat()},
            "tenants": {
                "total": len(tenants),
                "byState": states,
                "newInPeriod": sum(1 for t in tenants if t.created_at and frm <= t.created_at <= to),
            },
            "users": {"active": count(User, User.is_active.is_(True), User.tenant_id.isnot(None))},
            "activity": {
                "carsRegistered": count(Car),
                "carsAddedInPeriod": count(Car, Car.created_at >= frm, Car.created_at <= to),
                "invoicesInPeriod": count(Invoice, Invoice.created_at >= frm, Invoice.created_at <= to),
                "openDebts": count(Debt),
                "remindersSentInPeriod": count(
                    MessageLog, MessageLog.status == "sent", MessageLog.sent_at >= frm, MessageLog.sent_at <= to
                ),
            },
        }
    return _run(query)


@router.get("/revenue")
def revenue(request: Request, db: Session = Depends(get_db)):
    """CareCar keeps no price list or payment ledger for the platform, so only paid plans are counted."""
    _, denied = _guard("revenue:read", request)
    if denied:
        return denied

    def query():
        today = date.today()
        by_plan: dict[str, int] = {}
        for t in db.query(Tenant).filter(Tenant.subscription_ends_at >= today, Tenant.is_active.is_(True)).all():
            plan = t.plan.value if t.plan else "unknown"
            by_plan[plan] = by_plan.get(plan, 0) + 1
        return {
            "basis": "active_paid_subscriptions_count",
            "currency": "IQD",
            "amountIqd": None,
            "note": "CareCar records no platform prices or payments; amounts are not available.",
            "activePaidByPlan": by_plan,
        }
    return _run(query)


@router.get("/subscriptions")
def subscriptions(request: Request, db: Session = Depends(get_db)):
    _, denied = _guard("subscriptions:read", request)
    if denied:
        return denied

    def query():
        limit, offset = read_page(request)
        wanted = request.query_params.get("status")
        today = date.today()
        rows = db.query(Tenant).order_by(Tenant.created_at.desc()).all()
        items = [
            {
                "tenantId": t.id,
                "tenantName": t.name,
                "plan": t.plan.value if t.plan else None,
                "status": subscription_state(t, today),
                "startedAt": _iso(t.subscription_starts_at) or _iso(t.created_at),
                "renewsAt": _iso(t.subscription_ends_at),
                "trial": subscription_state(t, today) in ("trialing", "trial_expired"),
                "trialEndsAt": _iso(t.trial_ends_at),
                "pendingUpgradeTo": t.subscription_request_plan,
            }
            for t in rows
        ]
        if wanted:
            items = [i for i in items if i["status"] == wanted]
        page = items[offset: offset + limit]
        return {"items": page, "nextCursor": next_cursor(offset, limit, len(page))}
    return _run(query)


@router.get("/incidents")
def incidents(request: Request, db: Session = Depends(get_db)):
    _, denied = _guard("ops:read", request)
    if denied:
        return denied

    def query():
        since = read_since(request)
        rows = (
            db.query(MessageLog.tenant_id, MessageLog.status, MessageLog.reminder_type, func.count(MessageLog.id))
            .filter(MessageLog.sent_at >= since, MessageLog.status != "sent")
            .group_by(MessageLog.tenant_id, MessageLog.status, MessageLog.reminder_type)
            .all()
        )
        return {
            "since": since.isoformat(),
            "failedReminders": [
                {"tenantId": tid, "status": st, "type": rt, "count": n} for tid, st, rt, n in rows
            ],
        }
    return _run(query)


@router.get("/support/tickets")
def support_tickets(request: Request):
    _, denied = _guard("support:read", request)
    if denied:
        return denied
    return ok({"items": [], "nextCursor": None, "note": "CareCar has no support-ticket model yet."})


@router.get("/leads")
def leads(request: Request, db: Session = Depends(get_db)):
    """New center sign-ups and pending plan-upgrade requests. No contact details."""
    _, denied = _guard("sales:read", request)
    if denied:
        return denied

    def query():
        since = read_since(request)
        limit, offset = read_page(request)
        today = date.today()
        rows = (
            db.query(Tenant)
            .filter((Tenant.created_at >= since) | Tenant.subscription_request_plan.isnot(None))
            .order_by(Tenant.created_at.desc())
            .offset(offset)
            .limit(limit)
            .all()
        )
        items = [
            {
                "tenantId": t.id,
                "tenantName": t.name,
                "type": "upgrade_request" if t.subscription_request_plan else "signup",
                "specialty": t.specialty,
                "plan": t.plan.value if t.plan else None,
                "requestedPlan": t.subscription_request_plan,
                "status": subscription_state(t, today),
                "createdAt": _iso(t.created_at),
            }
            for t in rows
        ]
        return {"items": items, "nextCursor": next_cursor(offset, limit, len(items))}
    return _run(query)


def sign_webhook(secret: str, body: str, unix_seconds: int) -> str:
    v1 = hmac.new(secret.encode(), f"{unix_seconds}.{body}".encode(), hashlib.sha256).hexdigest()
    return f"t={unix_seconds},v1={v1}"


@router.post("/webhooks/test")
def webhook_test(request: Request):
    """Sends one signed app.test event to the company, proving both directions work."""
    key_id, denied = _guard("status:read", request)
    if denied:
        return denied
    url, secret = os.getenv("COMPANY_WEBHOOK_URL"), os.getenv("COMPANY_WEBHOOK_SECRET")
    app_id = os.getenv("COMPANY_APP_ID")
    if not url or not secret or not app_id:
        return error(503, "not_configured", "COMPANY_WEBHOOK_URL / COMPANY_WEBHOOK_SECRET are not set.")

    delivery = str(uuid.uuid4())
    body = json.dumps(
        {"id": delivery, "type": "app.test", "app": app_id,
         "occurredAt": datetime.now(timezone.utc).isoformat(), "data": {"requestedBy": key_id}},
        separators=(",", ":"),
    )
    try:
        res = httpx.post(
            url,
            content=body,
            headers={
                "Content-Type": "application/json",
                "X-BFAI-Event": "app.test",
                "X-BFAI-Delivery": delivery,
                "X-BFAI-Signature": sign_webhook(secret, body, int(time.time())),
            },
            timeout=10,
        )
    except httpx.HTTPError:
        log.exception("company webhook test failed")
        return error(502, "delivery_failed", "The company webhook could not be reached.")
    return ok({"deliveryId": delivery, "status": res.status_code})
