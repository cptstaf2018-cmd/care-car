import hashlib
import hmac
from datetime import date, datetime, timedelta

import pytest

from app.api import company
from app.models import Car, Plan, Tenant

TOKEN = "bfai_carecar_" + "a" * 43
FIN = "bfai_carecar_" + "b" * 43


def sha(v: str) -> str:
    return hashlib.sha256(v.encode()).hexdigest()


@pytest.fixture(autouse=True)
def company_env(monkeypatch):
    monkeypatch.setenv("COMPANY_APP_ID", "carecar")
    monkeypatch.setenv(
        "COMPANY_API_KEYS",
        f"hq:{sha(TOKEN)}:status:read|stats:read|subscriptions:read|ops:read|support:read|sales:read;"
        f"cfo:{sha(FIN)}:finance:read",
    )
    monkeypatch.delenv("COMPANY_WEBHOOK_URL", raising=False)
    company._hits.clear()


def auth(token=TOKEN):
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def centers(db):
    today = date.today()
    paid = Tenant(name="Paid", plan=Plan.pro, subscription_ends_at=today + timedelta(days=30), contact_phone="07701234567")
    trial = Tenant(name="Trial", trial_ends_at=datetime.utcnow() + timedelta(days=5))
    db.add_all([paid, trial])
    db.commit()
    db.add(Car(tenant_id=paid.id, plate_number="12345 baghdad", owner_name="Owner Secret", phone="07709999999"))
    db.commit()
    return paid, trial


def test_health_is_public(client):
    r = client.get("/company/v1/health")
    assert r.status_code == 200
    assert r.json()["ok"] is True and r.json()["app"] == "carecar"


def test_status_requires_a_token(client):
    assert client.get("/company/v1/status").status_code == 401


def test_unknown_token_is_401(client):
    assert client.get("/company/v1/status", headers=auth("bfai_carecar_" + "z" * 43)).status_code == 401


def test_other_apps_token_is_403(client):
    r = client.get("/company/v1/status", headers=auth("bfai_clinic_" + "a" * 43))
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "wrong_app"


def test_missing_scope_is_403(client):
    assert client.get("/company/v1/revenue", headers=auth()).status_code == 403


def test_finance_read_covers_revenue(client, centers):
    r = client.get("/company/v1/revenue", headers=auth(FIN))
    assert r.status_code == 200
    assert r.json()["data"]["activePaidByPlan"] == {"pro": 1}


def test_not_configured_is_503(client, monkeypatch):
    monkeypatch.setenv("COMPANY_API_KEYS", "")
    assert client.get("/company/v1/status", headers=auth()).status_code == 503


def test_rate_limit_after_60_calls(client):
    for _ in range(60):
        assert client.get("/company/v1/support/tickets", headers=auth()).status_code == 200
    assert client.get("/company/v1/support/tickets", headers=auth()).status_code == 429


def test_status_reports_db_up(client):
    r = client.get("/company/v1/status", headers=auth())
    assert r.status_code == 200
    assert r.json()["data"]["db"] == "up"


def test_stats_counts_without_personal_data(client, centers):
    r = client.get("/company/v1/stats", headers=auth())
    assert r.status_code == 200
    data = r.json()["data"]
    assert data["tenants"]["total"] == 2
    assert data["tenants"]["byState"] == {"active": 1, "trialing": 1}
    assert data["activity"]["carsRegistered"] == 1
    for secret in ("Owner Secret", "07709999999", "12345", "07701234567"):
        assert secret not in r.text


def test_stats_rejects_bad_period(client):
    assert client.get("/company/v1/stats?from=2026-12-01&to=2026-11-01", headers=auth()).status_code == 400


def test_subscriptions_filter_and_no_phone(client, centers):
    r = client.get("/company/v1/subscriptions?status=trialing", headers=auth())
    assert r.status_code == 200
    assert [i["tenantName"] for i in r.json()["data"]["items"]] == ["Trial"]
    assert "07701234567" not in r.text


def test_leads_lists_new_centers(client, centers):
    r = client.get("/company/v1/leads", headers=auth())
    assert r.status_code == 200
    assert {i["tenantName"] for i in r.json()["data"]["items"]} == {"Paid", "Trial"}


def test_incidents_and_tickets(client):
    assert client.get("/company/v1/incidents", headers=auth()).json()["data"]["failedReminders"] == []
    assert client.get("/company/v1/support/tickets", headers=auth()).json()["data"]["items"] == []


def test_webhook_test_503_when_unconfigured(client):
    assert client.post("/company/v1/webhooks/test", headers=auth()).status_code == 503


def test_parse_keys_splits_only_first_two_colons():
    keys = company.parse_keys(f"bad:nothex:x;ok:{sha('t')}:a:read|b:read")
    assert [k["key_id"] for k in keys] == ["ok"]
    assert keys[0]["scopes"] == {"a:read", "b:read"}


def test_sign_webhook():
    expected = hmac.new(b"s", b"5.{}", hashlib.sha256).hexdigest()
    assert company.sign_webhook("s", "{}", 5) == f"t=5,v1={expected}"
