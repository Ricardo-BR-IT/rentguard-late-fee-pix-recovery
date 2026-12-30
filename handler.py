"""
handler.py – RentGuard – Late Fee & PIX Recovery
Core actions:
    - calculate_recovery
    - sync_overdue_rents
    - generate_pix_link
"""

from __future__ import annotations
import json, re, hashlib, hmac, datetime, decimal, urllib.parse
from typing import Any, Dict, Optional

try:
    import httpx  # type: ignore
except Exception:  # pragma: no cover
    httpx = None  # noqa: N806

_D = decimal.Decimal
_TWO_PLACES = decimal.Decimal("0.01")


def _to_decimal(v: Any) -> _D:
    return _D(str(v)).quantize(_TWO_PLACES)


def _mod11(num: str) -> int:
    total, w = 0, 2
    for d in reversed(num):
        total += int(d) * w
        w = 3 if w == 9 else w + 1
    return (total * 10) % 11 % 10


def validate_cpf(cpf: str) -> bool:
    cpf = re.sub(r"\D", "", cpf)
    if len(cpf) != 11 or cpf == cpf[0] * 11:
        return False
    return _mod11(cpf[:9]) == int(cpf[9]) and _mod11(cpf[:10]) == int(cpf[10])


def _crc16_ccitt(data: bytes) -> int:
    crc = 0x0000
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = (crc << 1) ^ 0x1021 if crc & 0x8000 else crc << 1
            crc &= 0xFFFF
    return crc


def _build_pix_brcode(p: Dict[str, Any]) -> str:
    def fmt(id_, val):
        return f"{id_}{val}" if id_ == "54" else f"{id_}{len(val):02d}{val}"
    amt = f"{_to_decimal(p['amount']):.2f}"
    txid = p.get("txid", datetime.datetime.utcnow().strftime("%Y%m%d%H%M%S"))
    br = (
        fmt("00", "01")
        + fmt("26", fmt("00", "BR.GOV.BCB.PIX") + fmt("01", txid))
        + fmt("52", "0000")
        + fmt("53", "986")
        + fmt("54", amt)
        + fmt("58", "BR")
        + fmt("59", p.get("merchant_name", "RentGuard"))
        + fmt("60", p.get("city", "BRASILIA"))
    )
    crc = _crc16_ccitt(br.encode() + b"6304")
    br += fmt("63", f"{crc:04X}")
    return br


def calculate_recovery(p: Dict[str, Any]) -> Dict[str, Any]:
    rent = _to_decimal(p["rent_amount"])
    days = int(p["days_overdue"])
    fine_rate = _to_decimal(p.get("late_fee_rate", 0.02))
    int_month = _to_decimal(p.get("interest_rate_monthly", 0.01))
    fine = (rent * fine_rate).quantize(_TWO_PLACES)
    daily = int_month / _D("30")
    interest = (rent * daily * days).quantize(_TWO_PLACES)
    gross = rent + fine + interest
    cap = (rent * _D("0.30")).quantize(_TWO_PLACES)
    recoverable = min(gross, cap)
    return {
        "status": "calculated",
        "rent_amount": float(rent),
        "fine": float(fine),
        "interest": float(interest),
        "gross_total": float(gross),
        "max_recovery_cap": float(cap),
        "recoverable_amount": float(recoverable),
        "breakdown": {
            "principal": float(rent),
            "fine_rate": float(fine_rate),
            "interest_rate_monthly": float(int_month),
            "days_overdue": days,
        },
    }


def _asaas_headers(t: str) -> Dict[str, str]:
    return {"Authorization": f"Bearer {t}", "Content-Type": "application/json"}


def sync_overdue_rents(p: Dict[str, Any], ctx: Dict[str, Any]) -> Dict[str, Any]:
    token = ctx.get("access_token")
    if not token or not httpx:
        return {"status": "offline", "overdue_invoices": []}
    url = "https://www.asaas.com/api/v3/payments"
    params = {"status": "OVERDUE", "limit": 100}
    try:
        r = httpx.get(url, headers=_asaas_headers(token), params=params, timeout=10.0)
        r.raise_for_status()
        data = r.json()
        inv = [
            {
                "id": i["id"],
                "customer": i["customer"],
                "amount": float(i["value"]),
                "due_date": i["dueDate"],
                "days_overdue": (
                    datetime.date.today()
                    - datetime.datetime.strptime(i["dueDate"], "%Y-%m-%d").date()
                ).days,
            }
            for i in data.get("data", [])
        ]
        return {"status": "synced", "overdue_invoices": inv}
    except Exception as exc:  # pragma: no cover
        return {"status": "error", "error": str(exc), "overdue_invoices": []}


def generate_pix_link(p: Dict[str, Any]) -> Dict[str, Any]:
    amt = _to_decimal(p["amount"])
    txid = p.get("txid") or datetime.datetime.utcnow().strftime("%Y%m%d%H%M%S")
    br = _build_pix_brcode({"amount": amt, "txid": txid, "merchant_name": p.get("merchant_name", "RentGuard")})
    link = f"https://pix.bcb.gov.br/qr/{urllib.parse.quote(br, safe='')}"
    return {"status": "generated", "brcode": br, "pix_link": link, "amount": float(amt), "txid": txid}


_ACTION_MAP = {
    "calculate_recovery": calculate_recovery,
    "sync_overdue_rents": sync_overdue_rents,
    "generate_pix_link": generate_pix_link,
}


def execute_action(action: str, payload: Dict[str, Any], tenant_ctx: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(payload, dict):
        raise TypeError("payload must be a dict")
    if not isinstance(tenant_ctx, dict):
        raise TypeError("tenant_ctx must be a dict")
    func = _ACTION_MAP.get(action)
    if not func:
        raise ValueError(f"Unsupported action: {action}")
    return func(payload, tenant_ctx) if action == "sync_overdue_rents" else func(payload)


def _classify_webhook(e: str) -> Optional[str]:
    return {
        "invoice.payment_failed": "calculate_recovery",
        "PAYMENT_OVERDUE": "calculate_recovery",
        "order.created": "generate_pix_link",
        "order.paid": None,
    }.get(e)


def handle_webhook(event_type: str, payload: Dict[str, Any], tenant_ctx: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(event_type, str):
        raise TypeError("event_type must be a string")
    if not isinstance(payload, dict):
        raise TypeError("payload must be a dict")
    action = _classify_webhook(event_type)
    result: Dict[str, Any] = {"handled": True, "event_type": event_type, "action": action}
    if action:
        if action == "calculate_recovery":
            rec = {
                "rent_amount": payload.get("value", 0),
                "days_overdue": payload.get("daysOverdue", 0),
                "late_fee_rate": 0.02,
                "interest_rate_monthly": 0.01,
            }
            result["action_result"] = execute_action(action, rec, tenant_ctx)
        elif action == "generate_pix_link":
            pix = {
                "amount": payload.get("value", 0),
                "txid": payload.get("id"),
                "merchant_name": payload.get("customerName", "RentGuard"),
            }
            result["action_result"] = execute_action(action, pix, tenant_ctx)
    else:
        result["action_result"] = {"status": "no_action"}
    return result