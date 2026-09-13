"""
routers/webhooks.py

Flutterwave calls this URL directly from their servers whenever a payment
completes — including subscription renewals, which the browser-redirect
flow in signup.py never sees (the customer isn't there for those). This is
the actual source of truth for keeping subscriptions active over time.

Configure in the Flutterwave dashboard: Settings -> Webhooks ->
  https://<your-render-url>/api/webhooks/flutterwave

Also set a "Secret Hash" there and put the same value in the
FLW_WEBHOOK_SECRET env var — this is how we confirm the request really
came from Flutterwave and not someone spoofing the endpoint.
"""
from __future__ import annotations

import os
from datetime import datetime, timedelta

from fastapi import APIRouter, Request, HTTPException

from db.database import get_db, log_action
from services import flutterwave

router = APIRouter(tags=["webhooks"])

FLW_WEBHOOK_SECRET = os.getenv("FLW_WEBHOOK_SECRET")
PLAN_DURATION_DAYS = {"monthly": 30, "yearly": 365}


@router.post("/webhooks/flutterwave")
async def flutterwave_webhook(request: Request):
    if FLW_WEBHOOK_SECRET:
        signature = request.headers.get("verif-hash")
        if signature != FLW_WEBHOOK_SECRET:
            raise HTTPException(401, "Invalid webhook signature")

    body = await request.json()
    tx_ref = body.get("data", {}).get("tx_ref")
    transaction_id = body.get("data", {}).get("id")
    if not tx_ref or not transaction_id:
        return {"ok": True}  # nothing actionable, acknowledge anyway

    # Always re-verify server-side, even for webhooks — never trust the
    # payload alone, per Flutterwave's own guidance.
    try:
        verified = flutterwave.verify_transaction(str(transaction_id))
    except flutterwave.FlutterwaveError:
        return {"ok": True}  # not a successful payment, nothing to do

    with get_db() as conn:
        pending = conn.execute(
            "SELECT * FROM pending_signups WHERE tx_ref = ?", (tx_ref,)
        ).fetchone()

        if pending:
            # Initial signup payment — mark paid (admin still approves separately)
            if pending["status"] == "pending":
                conn.execute(
                    "UPDATE pending_signups SET status = 'paid', flw_transaction_id = ?, "
                    "paid_at = datetime('now') WHERE tx_ref = ?",
                    (str(transaction_id), tx_ref),
                )
                log_action(None, "SIGNUP_PAID_WEBHOOK", f"'{pending['username']}' paid via webhook")
            continue_user_id_var = None
        else:
            # Not a first-time signup — likely a renewal charge for an
            # already-approved user. Match by email against subscriptions.
            email = verified.get("customer", {}).get("email")
            user_row = conn.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone()
            continue_user_id_var = user_row["id"] if user_row else None

        if continue_user_id_var:
            sub = conn.execute(
                "SELECT * FROM subscriptions WHERE user_id = ?", (continue_user_id_var,)
            ).fetchone()
            plan = sub["plan"] if sub else "monthly"
            new_period_end = (datetime.utcnow() + timedelta(days=PLAN_DURATION_DAYS.get(plan, 30))).isoformat()
            conn.execute(
                "INSERT INTO subscriptions (user_id, plan, status, current_period_end) "
                "VALUES (?, ?, 'active', ?) "
                "ON CONFLICT(user_id) DO UPDATE SET status='active', current_period_end=excluded.current_period_end, "
                "updated_at=datetime('now')",
                (continue_user_id_var, plan, new_period_end),
            )
            log_action(continue_user_id_var, "SUBSCRIPTION_RENEWED", f"extended to {new_period_end}")

    return {"ok": True}
