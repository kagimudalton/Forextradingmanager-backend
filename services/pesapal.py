"""
pesapal.py

Wraps Pesapal API 3.0 (REST/JSON) — replaces the former Flutterwave
integration. The customer is redirected to a Pesapal-hosted payment page
(iframe/redirect_url) where they pick their payment method (in Kenya/Uganda
this typically includes M-Pesa, MTN/Airtel Mobile Money, and cards). This
backend never touches card numbers or mobile money PINs.

--------------------------------------------------------------------------
SETUP (do this before going live):
--------------------------------------------------------------------------
1. Get your Consumer Key and Consumer Secret from the Pesapal merchant
   dashboard (developer.pesapal.com for sandbox, pay.pesapal.com for live).
2. Set these environment variables on Render:
     PESAPAL_CONSUMER_KEY     = your consumer key
     PESAPAL_CONSUMER_SECRET  = your consumer secret
     PESAPAL_ENVIRONMENT      = sandbox | production
     FRONTEND_URL             = https://kagimudalton.github.io/Forextradingmanager
   (FRONTEND_URL already existed for the previous Flutterwave setup — reused
   here for the same purpose: building callback/redirect URLs.)
3. Optional: PESAPAL_CURRENCY (defaults to "UGX"),
   PESAPAL_PRICE_MONTHLY / PESAPAL_PRICE_YEARLY (defaults below).
4. Nothing to manually register in the Pesapal dashboard — this module
   registers its own IPN URL automatically on first use each process
   lifetime (see _get_ipn_id below) and caches the ID in memory.

--------------------------------------------------------------------------
SECURITY — same principle as the previous Flutterwave integration:
--------------------------------------------------------------------------
The payment-callback redirect the customer's browser hits is NEVER trusted
on its own. Every code path here that grants anything calls
get_transaction_status() with our own Bearer token — a value only we can
produce — before treating a payment as real. This is true for both the
browser-redirect flow (routers/signup.py) and the server-to-server IPN
(routers/webhooks.py).
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
import urllib.error

PESAPAL_CONSUMER_KEY = os.getenv("PESAPAL_CONSUMER_KEY")
PESAPAL_CONSUMER_SECRET = os.getenv("PESAPAL_CONSUMER_SECRET")
PESAPAL_ENVIRONMENT = os.getenv("PESAPAL_ENVIRONMENT", "sandbox").lower()

BASE_URLS = {
    "sandbox": "https://cybqa.pesapal.com/pesapalv3",
    "production": "https://pay.pesapal.com/v3",
}
BASE_URL = BASE_URLS.get(PESAPAL_ENVIRONMENT, BASE_URLS["sandbox"])

FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:8000")
CURRENCY = os.getenv("PESAPAL_CURRENCY", "UGX")

PLAN_AMOUNTS = {
    # Adjust to your actual pricing. These are the amounts actually charged
    # (Pesapal doesn't have a "dashboard payment plan" concept like
    # Flutterwave did — the amount is simply whatever SubmitOrderRequest
    # sends, so these constants are now the source of truth for price).
    "monthly": float(os.getenv("PESAPAL_PRICE_MONTHLY", "15000")),
    "yearly": float(os.getenv("PESAPAL_PRICE_YEARLY", "150000")),
}

# Module-level cache — a 5-minute-lived auth token and a process-lifetime
# IPN ID, so we're not re-authenticating or re-registering on every call.
_token_cache = {"token": None, "expires_at": 0}
_ipn_id_cache = {"ipn_id": os.getenv("PESAPAL_IPN_ID")}  # optional manual override


class PesapalError(Exception):
    pass


def _request(method: str, path: str, payload: dict | None = None, auth_token: str | None = None) -> dict:
    url = f"{BASE_URL}{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/json")
    req.add_header("Content-Type", "application/json")
    if auth_token:
        req.add_header("Authorization", f"Bearer {auth_token}")

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        raise PesapalError(f"Pesapal API error {e.code} on {path}: {body}") from e
    except urllib.error.URLError as e:
        raise PesapalError(f"Could not reach Pesapal ({path}): {e}") from e


def _get_token() -> str:
    """Returns a cached Bearer token, refreshing it if expired or about to
    expire. Pesapal tokens are valid ~5 minutes; we refresh a bit early."""
    if not PESAPAL_CONSUMER_KEY or not PESAPAL_CONSUMER_SECRET:
        raise PesapalError("PESAPAL_CONSUMER_KEY / PESAPAL_CONSUMER_SECRET are not configured on the server")

    if _token_cache["token"] and time.time() < _token_cache["expires_at"]:
        return _token_cache["token"]

    result = _request("POST", "/api/Auth/RequestToken", {
        "consumer_key": PESAPAL_CONSUMER_KEY,
        "consumer_secret": PESAPAL_CONSUMER_SECRET,
    })
    token = result.get("token")
    if not token:
        raise PesapalError(f"Authentication failed: {result}")

    _token_cache["token"] = token
    _token_cache["expires_at"] = time.time() + 4 * 60  # refresh a minute early
    return token


def ensure_ipn_registered(backend_base_url: str) -> str:
    """Call this once at app startup with this backend's own public URL
    (e.g. https://forextradingmanager-backend.onrender.com) to register the
    IPN endpoint and cache the ipn_id for the rest of the process's life.
    Safe to call repeatedly — Pesapal allows multiple registrations and we
    only register once per process anyway due to the cache."""
    if _ipn_id_cache["ipn_id"]:
        return _ipn_id_cache["ipn_id"]

    token = _get_token()
    ipn_notification_url = f"{backend_base_url.rstrip('/')}/api/webhooks/pesapal/ipn"

    result = _request("POST", "/api/URLSetup/RegisterIPN", {
        "url": ipn_notification_url,
        "ipn_notification_type": "GET",
    }, auth_token=token)

    ipn_id = result.get("ipn_id")
    if not ipn_id:
        raise PesapalError(f"IPN registration failed: {result}")

    _ipn_id_cache["ipn_id"] = ipn_id
    return ipn_id


def submit_order(order_id: str, plan: str, email: str, username: str, phone_number: str | None = None) -> dict:
    """Creates a Pesapal order and returns {"order_tracking_id", "redirect_url"}
    for the caller to redirect the customer's browser to."""
    if plan not in PLAN_AMOUNTS:
        raise PesapalError("Invalid plan")
    if not _ipn_id_cache["ipn_id"]:
        raise PesapalError("Pesapal IPN is not registered yet — ensure_ipn_registered() must run at startup")

    token = _get_token()

    billing_address = {"email_address": email}
    if phone_number:
        billing_address["phone_number"] = phone_number
    # first_name/last_name aren't collected on our signup form; Pesapal
    # accepts billing_address without them.

    payload = {
        "id": order_id,  # our tx_ref — unique merchant reference
        "currency": CURRENCY,
        "amount": PLAN_AMOUNTS[plan],
        "description": f"QUANTIS {plan} subscription",
        "callback_url": f"{FRONTEND_URL.rstrip('/')}/signup.html?step=callback",
        "notification_id": _ipn_id_cache["ipn_id"],
        "billing_address": billing_address,
    }

    result = _request("POST", "/api/Transactions/SubmitOrderRequest", payload, auth_token=token)

    if _has_error(result):
        raise PesapalError(f"SubmitOrderRequest failed: {result}")
    redirect_url = result.get("redirect_url")
    order_tracking_id = result.get("order_tracking_id")
    if not redirect_url or not order_tracking_id:
        raise PesapalError(f"Unexpected SubmitOrderRequest response: {result}")

    return {"order_tracking_id": order_tracking_id, "redirect_url": redirect_url, "merchant_reference": order_id}


def _has_error(result: dict) -> bool:
    """Pesapal always includes an `error` object; on success all its fields
    are None. Only treat it as an error if it actually carries something."""
    err = result.get("error")
    if not err:
        return False
    if isinstance(err, dict):
        return any(v for v in err.values())
    return True


def get_transaction_status(order_tracking_id: str) -> dict:
    """The one function every payment flow in this app must call before
    trusting that money actually moved. Returns the verified status data
    on success, raises PesapalError if the payment did not complete."""
    token = _get_token()
    result = _request(
        "GET", f"/api/Transactions/GetTransactionStatus?orderTrackingId={order_tracking_id}",
        auth_token=token,
    )

    if _has_error(result):
        raise PesapalError(f"GetTransactionStatus failed: {result}")

    status_desc = (result.get("payment_status_description") or "").upper()
    if status_desc != "COMPLETED":
        raise PesapalError(f"Transaction not completed (status: {status_desc or 'UNKNOWN'})")

    return result


def request_refund(order_tracking_id: str, username: str, remarks: str) -> dict:
    """Ask Pesapal to refund a COMPLETED payment in full to the wallet/card it
    came from. Re-verifies the payment with Pesapal first, so the
    confirmation code and amount always come from Pesapal, never the browser.
    Mobile money can only be refunded in full, and each payment only once.
    Pesapal still needs the merchant to approve the request on their side."""
    verified = get_transaction_status(order_tracking_id)  # raises unless COMPLETED
    code = verified.get("confirmation_code")
    amount = verified.get("amount")
    if not code or not amount:
        raise PesapalError(f"Pesapal did not return a confirmation code/amount: {verified}")

    token = _get_token()
    result = _request("POST", "/api/Transactions/RefundRequest", {
        "confirmation_code": code,
        "amount": float(amount),
        "username": username,
        "remarks": remarks[:100],
    }, auth_token=token)

    if _has_error(result) or str(result.get("status", "200")) not in ("200", "OK"):
        raise PesapalError(f"Refund rejected by Pesapal: {result.get('message') or result}")
    return {"confirmation_code": code, "amount": float(amount), "message": result.get("message", "")}
