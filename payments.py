"""Flutterwave Standard (v3) checkout. Every payment is verified server-side with the secret key:
neither the browser redirect nor the webhook body is trusted on its own."""
import hmac

import requests

import track
from config import FLW_SECRET_HASH, FLW_SECRET_KEY, PUBLIC_URL

API = "https://api.flutterwave.com/v3"


class PayError(Exception):
    def __init__(self, msg, detail=""):
        super().__init__(msg)
        self.detail = detail  # Flutterwave's own reason: shown to the owner and written to the logs, never to customers


def enabled() -> bool:
    """Payments switch on when the secret key and site address are set AND records survive restarts (Postgres).
    The webhook hash is strongly recommended but not required to start a payment (the return page verifies it too)."""
    return bool(FLW_SECRET_KEY and PUBLIC_URL) and track.storage_kind() != "temporary"


def key_kind(k=None) -> str:
    """What kind of key was pasted? (Describes the format only, never reveals the key.)"""
    k = FLW_SECRET_KEY if k is None else k
    if not k:
        return "missing"
    if any(ch in k for ch in ' "\'\n\t'):
        return "contains spaces or quotes (paste the key alone, with no quotes)"
    if k.startswith("FLWPUBK"):
        return "PUBLIC key: wrong key, the SECRET key is needed"
    if k.startswith("FLWSECK_TEST"):
        return "TEST key (live payments need the LIVE secret key)"
    if k.startswith("FLWSECK-"):
        return "live secret key"
    return "unrecognised format: not a Flutterwave v3 secret key (it should start with FLWSECK-)"


def _headers():
    return {"Authorization": f"Bearer {FLW_SECRET_KEY}", "Content-Type": "application/json"}


def init_checkout(tx_ref, amount, currency, email, redirect_url, title, description) -> str:
    try:
        r = requests.post(f"{API}/payments", headers=_headers(), timeout=20, json={
            "tx_ref": tx_ref, "amount": amount, "currency": currency, "redirect_url": redirect_url,
            "customer": {"email": email, "name": email.split("@")[0][:40] or "Customer"},
            "customizations": {"title": title, "description": description},
        })
        body = r.json()
    except Exception as exc:
        raise PayError("Could not reach Flutterwave", exc.__class__.__name__)
    link = (body.get("data") or {}).get("link")
    if r.status_code != 200 or body.get("status") != "success" or not link:
        raise PayError("Flutterwave refused to start the payment", f"HTTP {r.status_code}: {body.get('message') or body.get('status')}")
    return link


def verify(transaction_id=None, tx_ref=None) -> dict:
    """Ask Flutterwave directly what happened to this payment."""
    try:
        if transaction_id:
            r = requests.get(f"{API}/transactions/{transaction_id}/verify", headers=_headers(), timeout=20)
        else:
            r = requests.get(f"{API}/transactions/verify_by_reference", params={"tx_ref": tx_ref}, headers=_headers(), timeout=20)
        body = r.json()
    except Exception as exc:
        raise PayError(f"Verification failed: {exc.__class__.__name__}")
    if r.status_code != 200 or body.get("status") != "success" or not isinstance(body.get("data"), dict):
        raise PayError("Verification not available")
    return body["data"]


def check_ok(data: dict, payment: dict) -> bool:
    """The payment really succeeded, for THIS reference, in the right currency, for at least the plan price."""
    try:
        return (str(data.get("status", "")).lower() == "successful"
                and data.get("tx_ref") == payment["tx_ref"]
                and data.get("currency") == payment["currency"]
                and float(data.get("amount", 0)) + 0.01 >= float(payment["amount"]))
    except (TypeError, ValueError):
        return False


def webhook_ok(header_value) -> bool:
    return bool(FLW_SECRET_HASH) and bool(header_value) and hmac.compare_digest(str(header_value), FLW_SECRET_HASH)


def diagnose() -> dict:
    """Owner-only self-test: what is set, what kind of key it is, and what Flutterwave says when we try."""
    out = {"key": key_kind(), "webhook_hash_set": bool(FLW_SECRET_HASH), "public_url": PUBLIC_URL or "MISSING",
           "storage": track.storage_kind(), "payments_enabled": enabled()}
    problems = []
    if not FLW_SECRET_KEY:
        problems.append("FLW_SECRET_KEY is not set")
    if not PUBLIC_URL:
        problems.append("PUBLIC_URL is not set (e.g. https://edge-analytics-8z95.onrender.com)")
    if track.storage_kind() == "temporary":
        problems.append("DATABASE_URL is not set: payments stay off until a persistent database is connected")
    if not FLW_SECRET_HASH:
        problems.append("FLW_SECRET_HASH is not set: payments work, but customers who close the page before returning are not activated automatically")
    if FLW_SECRET_KEY:
        try:  # harmless call that needs a valid secret key
            r = requests.get(f"{API}/banks/NG", headers=_headers(), timeout=15)
            msg = (r.json() or {}).get("message") if r.headers.get("content-type", "").startswith("application/json") else ""
            out["key_check"] = {"http": r.status_code, "ok": r.status_code == 200, "message": msg}
            if r.status_code != 200:
                problems.append(f"Flutterwave rejected the key ({r.status_code}: {msg or 'no message'})")
        except Exception as exc:
            out["key_check"] = {"ok": False, "message": exc.__class__.__name__}
        if PUBLIC_URL:
            try:  # the exact call a customer's Subscribe tap makes (amount 100, nothing is charged)
                init_checkout("diag_" + str(abs(hash(FLW_SECRET_KEY)))[:8], 100, "NGN", "diagnostic@example.com",
                              PUBLIC_URL + "/pay/return", "Edge Analytics", "Diagnostic")
                out["checkout_check"] = {"ok": True}
            except PayError as exc:
                out["checkout_check"] = {"ok": False, "message": str(exc), "detail": exc.detail}
                problems.append(f"Flutterwave would not start a checkout ({exc.detail})")
    out["problems"] = problems or ["none found"]
    return out
