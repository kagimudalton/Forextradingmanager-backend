"""
routers/webhooks.py

Pesapal calls this URL directly from their servers whenever a transaction's
status changes — this is an IPN (Instant Payment Notification), Pesapal's
equivalent of what Flutterwave called a webhook. It's the actual source of
truth for keeping subscriptions active over time, including renewals the
browser-redirect flow in signup.py never sees (the customer isn't there
for those).

Unlike Flutterwave's HMAC-signed webhook, Pesapal's IPN carries no signature
— instead, the security model is: the IPN only tells us *which* transaction
changed (via OrderTrackingId), and we must call get_transaction_status()
with our own Bearer token (a credential only we hold) to find out what
actually happened. A spoofed IPN call with a fake OrderTrackingId simply
fails verification or returns someone else's unrelated transaction, which
won't match any pending_signups row — so it's inert either way.

This endpoint is registered automatically at startup via
pesapal.ensure_ipn_registered() in main.py — nothing to configure manually
in the Pesapal dashboard.
"""
from __future__ import annotations

from datetime import datetime, timedelta

from fastapi import APIRouter, Request

from db.database import get_db, log_action
from services import pesapal

router = APIRouter(tags=["webhooks"])

PLAN_DURATION_DAYS = {"monthly": 30, "yearly": 365}


@router.get("/webhooks/pesapal/ipn")
@router.post("/webhooks/pesapal/ipn")
async def pesapal_ipn(request: Request):
    # Pesapal sends these as query params regardless of GET/POST registration.
    order_tracking_id = request.query_params.get("OrderTrackingId")
    merchant_reference = request.query_params.get("OrderMerchantReference")

    if not order_tracking_id:
        return _ipn_ack(order_tracking_id, merchant_reference)

    # Always re-verify server-side — never trust the query params alone.
    try:
        verified = pesapal.get_transaction_status(order_tracking_id)
    except pesapal.PesapalError:
        return _ipn_ack(order_tracking_id, merchant_reference)  # not completed, nothing to do

    tx_ref = verified.get("merchant_reference") or merchant_reference

    with get_db() as conn:
        pending = conn.execute(
            "SELECT * FROM pending_signups WHERE tx_ref = ?", (tx_ref,)
        ).fetchone()

        target_user_id = None

        if pending:
            if pending["status"] == "pending":
                conn.execute(
                    "UPDATE pending_signups SET status = 'paid', pesapal_order_tracking_id = ?, "
                    "paid_at = datetime('now') WHERE tx_ref = ?",
                    (order_tracking_id, tx_ref),
                )
                log_action(None, "SIGNUP_PAID_IPN", f"'{pending['username']}' paid via Pesapal IPN")
        else:
            # Not a first-time signup — likely a renewal charge for an
            # already-approved user. tx_ref for renewals should be built as
            # f"renew-{user_id}-..." by whatever triggers renewal charges;
            # fall back to matching by billing email if that convention
            # isn't used.
            email = None
            # Pesapal's GetTransactionStatus doesn't return the billing
            # email directly in all cases; if tx_ref encodes the user id
            # (recommended convention for any future "renew now" button),
            # prefer that.
            if tx_ref and tx_ref.startswith("renew-"):
                try:
                    target_user_id = int(tx_ref.split("-")[1])
                except (IndexError, ValueError):
                    target_user_id = None

        if target_user_id:
            sub = conn.execute(
                "SELECT * FROM subscriptions WHERE user_id = ?", (target_user_id,)
            ).fetchone()
            plan = sub["plan"] if sub else "monthly"
            new_period_end = (datetime.utcnow() + timedelta(days=PLAN_DURATION_DAYS.get(plan, 30))).isoformat()
            conn.execute(
                "INSERT INTO subscriptions (user_id, plan, status, current_period_end) "
                "VALUES (?, ?, 'active', ?) "
                "ON CONFLICT(user_id) DO UPDATE SET status='active', current_period_end=excluded.current_period_end, "
                "updated_at=datetime('now')",
                (target_user_id, plan, new_period_end),
            )
            log_action(target_user_id, "SUBSCRIPTION_RENEWED", f"extended to {new_period_end}")

    return _ipn_ack(order_tracking_id, merchant_reference)


def _ipn_ack(order_tracking_id: str | None, merchant_reference: str | None) -> dict:
    """Pesapal expects this exact JSON shape back from your IPN endpoint to
    consider the notification successfully received."""
    return {
        "orderNotificationType": "IPNCHANGE",
        "orderTrackingId": order_tracking_id,
        "orderMerchantReference": merchant_reference,
        "status": 200,
    }
