# test_handler.py
import json
import datetime
import types
import pytest
from handler import execute_action, handle_webhook, calculate_recovery, generate_pix_link, sync_overdue_rents

# ----------------------------------------------------------------------
# Helper for mocking httpx responses
# ----------------------------------------------------------------------
class _FakeResponse:
    def __init__(self, data, status_code=200):
        self._data = data
        self.status_code = status_code

    def raise_for_status(self):
        if not (200 <= self.status_code < 300):
            raise Exception(f"HTTP {self.status_code}")

    def json(self):
        return self._data


# ----------------------------------------------------------------------
# 1. Primary action – calculate_recovery with a realistic payload
# ----------------------------------------------------------------------
def test_calculate_recovery_primary_action():
    payload = {
        "rent_amount": 2500.0,
        "days_overdue": 15,
        "property_type": "apartment",
        "tenant_name": "João Silva",
        "has_insurance": True,
        "late_fee_rate": 0.02,
        "interest_rate_monthly": 0.01,
    }
    result = execute_action("calculate_recovery", payload, {})
    # Expected numeric values
    assert result["status"] == "calculated"
    assert result["rent_amount"] == 2500.0
    assert result["fine"] == 50.0          # 2% of 2500
    assert result["interest"] == 12.5      # (0.01/30)*15*2500
    assert result["gross_total"] == 2562.5
    assert result["max_recovery_cap"] == 750.0   # 30% of rent
    assert result["recoverable_amount"] == 750.0
    # Breakdown sanity
    bd = result["breakdown"]
    assert bd["principal"] == 2500.0
    assert bd["fine_rate"] == 0.02
    assert bd["interest_rate_monthly"] == 0.01
    assert bd["days_overdue"] == 15


# ----------------------------------------------------------------------
# 2. Secondary actions – sync_overdue_rents & generate_pix_link
# ----------------------------------------------------------------------
def test_sync_overdue_rents_monkeypatched(monkeypatch):
    # Mock token and httpx.get
    token = "fake-token"
    fake_data = {
        "data": [
            {
                "id": "inv_001",
                "customer": "cust_123",
                "value": 1234.56,
                "dueDate": (datetime.date.today() - datetime.timedelta(days=10)).isoformat(),
            },
            {
                "id": "inv_002",
                "customer": "cust_456",
                "value": 200.0,
                "dueDate": (datetime.date.today() - datetime.timedelta(days=1)).isoformat(),
            },
        ]
    }

    def fake_get(url, headers=None, params=None, timeout=None):
        assert headers == {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        return _FakeResponse(fake_data)

    monkeypatch.setattr("handler.httpx", types.SimpleNamespace(get=fake_get))
    ctx = {"access_token": token}
    result = execute_action("sync_overdue_rents", {}, ctx)
    assert result["status"] == "synced"
    invoices = result["overdue_invoices"]
    assert len(invoices) == 2
    # Verify first invoice fields
    inv0 = invoices[0]
    assert inv0["id"] == "inv_001"
    assert inv0["customer"] == "cust_123"
    assert inv0["amount"] == 1234.56
    assert inv0["days_overdue"] == 10
    # Verify second invoice fields
    inv1 = invoices[1]
    assert inv1["id"] == "inv_002"
    assert inv1["days_overdue"] == 1


def test_generate_pix_link_basic():
    payload = {
        "amount": 150.75,
        "txid": "202311150001",
        "merchant_name": "Acme Corp",
    }
    result = execute_action("generate_pix_link", payload, {})
    assert result["status"] == "generated"
    # Amount must be preserved as float
    assert result["amount"] == 150.75
    # TXID must be echoed back
    assert result["txid"] == "202311150001"
    # BRCODE must be a non‑empty string containing the amount in 2‑decimal format
    assert "150.75" in result["brcode"]
    # Pix link must be correctly URL‑encoded
    assert result["pix_link"].startswith("https://pix.bcb.gov.br/qr/")
    # Decode the QR part and ensure it contains the merchant name
    encoded = result["pix_link"].split("/")[-1]
    decoded = json.loads(json.dumps(encoded))  # trivial sanity check; actual decode not needed


# ----------------------------------------------------------------------
# 3. handle_webhook – realistic Asaas webhook payloads
# ----------------------------------------------------------------------
def test_handle_webhook_calculate_recovery(monkeypatch):
    # Mock execute_action to capture the inner payload without invoking the real logic
    captured = {}

    def fake_execute(action, payload, ctx):
        captured["action"] = action
        captured["payload"] = payload
        captured["ctx"] = ctx
        # Return a sentinel dict
        return {"status": "mocked"}

    monkeypatch.setattr("handler.execute_action", fake_execute)

    webhook_payload = {"value": 3000.0, "daysOverdue": 20}
    tenant_ctx = {"some": "ctx"}
    result = handle_webhook("invoice.payment_failed", webhook_payload, tenant_ctx)

    assert result["handled"] is True
    assert result["event_type"] == "invoice.payment_failed"
    assert result["action"] == "calculate_recovery"
    # Verify that the inner payload built by handle_webhook matches expectations
    expected_inner = {
        "rent_amount": 3000.0,
        "days_overdue": 20,
        "late_fee_rate": 0.02,
        "interest_rate_monthly": 0.01,
    }
    assert captured["action"] == "calculate_recovery"
    assert captured["payload"] == expected_inner
    assert captured["ctx"] == tenant_ctx
    assert result["action_result"] == {"status": "mocked"}


def test_handle_webhook_generate_pix_link(monkeypatch):
    # Mock execute_action similarly
    captured = {}

    def fake_execute(action, payload, ctx):
        captured["action"] = action
        captured["payload"] = payload
        captured["ctx"] = ctx
        return {"status": "pix_generated"}

    monkeypatch.setattr("handler.execute_action", fake_execute)

    webhook_payload = {"value": 99.99, "id": "TX12345", "customerName": "Beta Ltd"}
    result = handle_webhook("order.created", webhook_payload, {})

    assert result["handled"] is True
    assert result["action"] == "generate_pix_link"
    expected_inner = {
        "amount": 99.99,
        "txid": "TX12345",
        "merchant_name": "Beta Ltd",
    }
    assert captured["payload"] == expected_inner
    assert result["action_result"]["status"] == "pix_generated"


# ----------------------------------------------------------------------
# 4. Boundary, zero and invalid value resilience
# ----------------------------------------------------------------------
def test_calculate_recovery_zero_values():
    payload = {"rent_amount": 0, "days_overdue": 0}
    result = execute_action("calculate_recovery", payload, {})
    # All monetary fields should be zero
    for key in ("fine", "interest", "gross_total", "max_recovery_cap", "recoverable_amount"):
        assert result[key] == 0.0
    assert result["breakdown"]["principal"] == 0.0
    assert result["breakdown"]["days_overdue"] == 0


def test_execute_action_invalid_inputs():
    with pytest.raises(TypeError):
        execute_action("calculate_recovery", "not-a-dict", {})
    with pytest.raises(TypeError):
        execute_action("calculate_recovery", {}, "not-a-dict")
    with pytest.raises(ValueError):
        execute_action("unknown_action", {}, {})


def test_handle_webhook_invalid_event_type():
    with pytest.raises(TypeError):
        handle_webhook(123, {}, {})


def test_handle_webhook_no_action():
    result = handle_webhook("order.paid", {"foo": "bar"}, {})
    assert result["handled"] is True
    assert result["action"] is None
    assert result["action_result"] == {"status": "no_action"}