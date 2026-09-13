"""
routers/signup.py

Implements exactly the flow you described:
  1. Visitor fills in email/username/password + picks a plan (no auth needed —
     this is the public signup page)
  2. We create a `pending_signups` row and get a Flutterwave hosted checkout
     link, redirect them there
  3. They pay (MTN, Airtel, or card — Flutterwave's hosted page handles this)
  4. Flutterwave redirects back to us. We NEVER trust that redirect alone —
     we call verify_transaction() server-side. Only then does the row flip
     to 'paid'.
  5. The admin sees it in the Admin Panel's "Pending Signups" list and gets
     an alert (a log entry — visible immediately in Admin Panel > Logs).
  6. Admin clicks Approve -> a real row is created in `users` and the person
     can now log in.

No account is ever created just because a payment succeeded — approval is
a separate, deliberate admin action, exactly as you specified.
"""
from __future__ import annotations

import secrets

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, EmailStr

from db.database import get_db, log_action
from services.security import hash_password
from services import flutterwave

router = APIRouter(tags=["signup"])


class SignupRequest(BaseModel):
    email: EmailStr
    username: str
    password: str
    plan: str  # "monthly" | "yearly"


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
        payment_link = flutterwave.initiate_payment(tx_ref, payload.email, payload.username, payload.plan)
    except flutterwave.FlutterwaveError as e:
        raise HTTPException(502, f"Could not start payment: {e}")

    return {"payment_link": payment_link, "tx_ref": tx_ref}


class ConfirmRequest(BaseModel):
    tx_ref: str
    transaction_id: str


@router.post("/signup/confirm")
def confirm_signup(payload: ConfirmRequest):
    """Called by the frontend once Flutterwave redirects back. This is
    ONLY a trigger to check — the real confirmation is the server-side
    verify_transaction() call below, not anything the browser tells us."""
    with get_db() as conn:
        row = conn.execute(
            "SELECT * FROM pending_signups WHERE tx_ref = ?", (payload.tx_ref,)
        ).fetchone()
    if not row:
        raise HTTPException(404, "Signup request not found")

    if row["status"] in ("paid", "approved"):
        return {"status": row["status"]}

    try:
        verified = flutterwave.verify_transaction(payload.transaction_id)
    except flutterwave.FlutterwaveError as e:
        raise HTTPException(402, f"Payment could not be verified: {e}")

    # Cross-check the verified transaction actually matches this signup
    # request's tx_ref, so one person can't confirm someone else's row.
    if verified.get("tx_ref") != row["tx_ref"]:
        raise HTTPException(400, "Transaction reference mismatch")

    with get_db() as conn:
        conn.execute(
            "UPDATE pending_signups SET status = 'paid', flw_transaction_id = ?, "
            "paid_at = datetime('now') WHERE tx_ref = ?",
            (payload.transaction_id, payload.tx_ref),
        )
    log_action(
        None, "SIGNUP_PAID",
        f"'{row['username']}' ({row['email']}) paid for {row['plan']} plan — awaiting admin approval",
    )
    return {"status": "paid"}
