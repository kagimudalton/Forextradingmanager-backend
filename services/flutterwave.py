"""
flutterwave.py

Wraps Flutterwave's "Standard" hosted checkout — the customer is redirected
to a Flutterwave-hosted page where they pick MTN Mobile Money, Airtel Money,
or Visa/Mastercard, and enter their payment details there. This backend
never touches card numbers or mobile money PINs, which keeps you out of
PCI/compliance scope entirely.

SETUP (do this before going live):
1. Create a Flutterwave account at https://dashboard.flutterwave.com
2. Get your Secret Key: Settings -> API Keys (starts with FLWSECK-)
3. Create two Payment Plans (Settings -> Collect Payments -> Payment Plans):
   one "monthly", one "yearly" — note each Plan ID.
4. Set these environment variables on Render:
     FLW_SECRET_KEY        = your secret key
     FLW_PLAN_ID_MONTHLY   = monthly plan ID
     FLW_PLAN_ID_YEARLY    = yearly plan ID
     FRONTEND_URL          = https://kagimudalton.github.io/Forextradingmanager
5. In Flutterwave dashboard, add a webhook pointing at:
     https://<your-render-url>/api/webhooks/flutterwave
   (this is what keeps subscriptions renewing correctly even if a customer
   closes their browser mid-payment)

IMPORTANT: Flutterwave's own docs are explicit that the redirect/callback
alone is not a trustworthy signal of payment success — you must always call
the verify-transaction endpoint server-side before granting anything. Every
code path below does that; nothing here trusts client-supplied data alone.

Test with Flutterwave's sandbox/test mode and test cards before switching
to live keys.
"""
from __future__ import annotations

import json
import os
import urllib.request
import urllib.error

FLW_SECRET_KEY = os.getenv("FLW_SECRET_KEY")
FLW_BASE_URL = "https://api.flutterwave.com/v3"
FRONTEND_URL = os.getenv("FRONTEND_URL", "http://localhost:8000")

PLAN_IDS = {
    "monthly": os.getenv("FLW_PLAN_ID_MONTHLY"),
    "yearly": os.getenv("FLW_PLAN_ID_YEARLY"),
}

PLAN_AMOUNTS = {
    # Fallback display amounts if you haven't set up dashboard plans yet.
    # The actual charged amount is controlled by the Payment Plan in
    # Flutterwave once FLW_PLAN_ID_* is set — these are just for display
    # text and the case where no plan ID is configured.
    "monthly": 15000,   # e.g. UGX/local currency units — adjust to your pricing
    "yearly": 150000,
}


class FlutterwaveError(Exception):
    pass


def _request(method: str, path: str, payload: dict | None = None) -> dict:
    if not FLW_SECRET_KEY:
        raise FlutterwaveError("FLW_SECRET_KEY is not configured on the server")

    url = f"{FLW_BASE_URL}{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {FLW_SECRET_KEY}")
    req.add_header("Content-Type", "application/json")

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode()
        raise FlutterwaveError(f"Flutterwave API error {e.code}: {body}") from e


def initiate_payment(tx_ref: str, email: str, username: str, plan: str) -> str:
    """Creates a hosted checkout session and returns the payment link URL
    to redirect the customer's browser to."""
    if plan not in ("monthly", "yearly"):
        raise FlutterwaveError("Invalid plan")

    payload = {
        "tx_ref": tx_ref,
        "amount": PLAN_AMOUNTS[plan],
        "currency": os.getenv("FLW_CURRENCY", "UGX"),
        "redirect_url": f"{FRONTEND_URL}/signup.html?step=callback",
        "customer": {"email": email, "name": username},
        "payment_options": "card,mobilemoneyuganda,mobilemoneyghana",
        "customizations": {
            "title": "QUANTIS Subscription",
            "description": f"QUANTIS {plan} subscription",
        },
    }

    plan_id = PLAN_IDS.get(plan)
    if plan_id:
        payload["payment_plan"] = plan_id

    result = _request("POST", "/payments", payload)
    if result.get("status") != "success":
        raise FlutterwaveError(f"Failed to initiate payment: {result}")

    return result["data"]["link"]


def verify_transaction(transaction_id: str) -> dict:
    """The one function every payment flow in this app must call before
    trusting that money actually moved. Returns the verified transaction
    data on success, raises FlutterwaveError otherwise."""
    result = _request("GET", f"/transactions/{transaction_id}/verify")

    if result.get("status") != "success":
        raise FlutterwaveError(f"Verification call failed: {result}")

    data = result["data"]
    if data.get("status") != "successful":
        raise FlutterwaveError(f"Transaction not successful: {data.get('status')}")

    return data
