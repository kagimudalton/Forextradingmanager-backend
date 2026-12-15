"""
routers/signup.py

Same flow as before, now backed by Pesapal instead of Flutterwave:
  1. Visitor fills in email/username/password + picks a plan (no auth needed —
     this is the public signup page)
  2. We create a `pending_signups` row and submit a Pesapal order, getting
     back a redirect_url to send them to
  3. They pay on Pesapal's hosted page (mobile money, card, etc.)
  4. Pesapal redirects back to us. We NEVER trust that redirect alone — we
     call get_transaction_status() server-side. Only then does the row flip
     to 'paid'.
  5. The admin sees it in the Admin Panel's "Pending Signups" list and gets
     an alert (a log entry — visible immediately in Admin Panel > Logs).
  6. Admin clicks Approve -> a real row is created in `users` and the person
     can now log in.

No account is ever created just because a payment succeeded — approval is
a separate, deliberate admin action, unchanged from before.
"""
from __future__ import annotations

import secrets

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, EmailStr

from db.database import get_db, log_action
from services.security import hash_password
from services import pesapal, notify

router = APIRouter(tags=["signup"])


@router.get("/signup/plans")
def get_plans():
    """Public — lets the signup page show the real prices instead of
    hardcoding them, so they can never drift from what is actually charged."""
    return {"currency": pesapal.CURRENCY, "plans": pesapal.PLAN_AMOUNTS, "email_notifications": notify.enabled()}


class SignupRequest(BaseModel):
    email: EmailStr
    username: str
    password: str
    plan: str  # "monthly" | "yearly"
    phone_number: str | None = None  # optional — improves the mobile money UX on Pesapal's page


@router.post("/signup/initiate")
def initiate_signup(payload: SignupRequest):
    if payload.plan not in ("monthly", "yearly"):
        raise HTTPException(400, "Invalid plan")
    if len(payload.password) < 6:
        raise HTTPException(400, "Password must be at least 6 characters")

    with get_db() as conn:
        existing = conn.execute(
            "SELECT id FROM users WHERE username = ?", (payload.username,)
        ).fetchone()
        if existing:
            raise HTTPException(400, "Username already taken")

        existing_pending = conn.execute(
            "SELECT id FROM pending_signups WHERE username = ? AND status != 'rejected'",
            (payload.username,),
        ).fetchone()
        if existing_pending:
            raise HTTPException(400, "A signup request for this username is already in progress")

        tx_ref = f"quantis-{secrets.token_hex(8)}"
        conn.execute(
            "INSERT INTO pending_signups (email, username, password_hash, plan, tx_ref, status) "
            "VALUES (?, ?, ?, ?, ?, 'pending')",
            (payload.email, payload.username, hash_password(payload.password), payload.plan, tx_ref),
        )

    try:
        order = pesapal.submit_order(tx_ref, payload.plan, payload.email, payload.username, payload.phone_number)
    except pesapal.PesapalError as e:
        raise HTTPException(502, f"Could not start payment: {e}")

    with get_db() as conn:
        conn.execute(
            "UPDATE pending_signups SET pesapal_order_tracking_id = ? WHERE tx_ref = ?",
            (order["order_tracking_id"], tx_ref),
        )

    return {"payment_link": order["redirect_url"], "tx_ref": tx_ref, "order_tracking_id": order["order_tracking_id"]}


class ConfirmRequest(BaseModel):
    tx_ref: str
    order_tracking_id: str


@router.post("/signup/confirm")
def confirm_signup(payload: ConfirmRequest):
    """Called by the frontend once Pesapal redirects back to
    signup.html?step=callback. This is ONLY a trigger to check — the real
    confirmation is the server-side get_transaction_status() call below,
    not anything the browser tells us."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM pending_signups WHERE tx_ref = ?", (payload.tx_ref,)
        ).fetchone()
    if not row:
        raise HTTPException(404, "Signup request not found")

    if row["status"] in ("paid", "approved"):
        return {"status": row["status"]}

    try:
        verified = pesapal.get_transaction_status(payload.order_tracking_id)
    except pesapal.PesapalError as e:
        raise HTTPException(402, f"Payment could not be verified: {e}")

    # Cross-check the verified transaction actually matches this signup
    # request's merchant reference, so one person can't confirm someone
    # else's row using a different order_tracking_id.
    if verified.get("merchant_reference") != row["tx_ref"]:
        raise HTTPException(400, "Transaction reference mismatch")

    with get_db() as conn:
        conn.execute(
            "UPDATE pending_signups SET status = 'paid', pesapal_order_tracking_id = ?, "
            "paid_at = datetime('now') WHERE tx_ref = ?",
            (payload.order_tracking_id, payload.tx_ref),
        )
    log_action(
        None, "SIGNUP_PAID",
        f"'{row['username']}' ({row['email']}) paid for {row['plan']} plan — awaiting admin approval",
    )
    notify.payment_received(row["email"], row["username"])
    return {"status": "paid"}
