from datetime import datetime

from fastapi import APIRouter, HTTPException, Response, Cookie, status
from pydantic import BaseModel

from db.database import get_db, log_action
from services.security import verify_password, create_session, destroy_session, get_current_user

router = APIRouter(tags=["auth"])


class LoginRequest(BaseModel):
    username: str
    password: str


@router.post("/login")
def login(payload: LoginRequest, response: Response):
    sub = None
    with get_db() as conn:
        row = conn.execute(
            "SELECT id, username, password_hash, role, is_active FROM users WHERE username = ?",
            (payload.username,),
        ).fetchone()

        if row and row["role"] != "ADMIN":
            sub = conn.execute(
                "SELECT status, current_period_end FROM subscriptions WHERE user_id = ?", (row["id"],)
            ).fetchone()

    if not row:
        # No account yet — maybe they paid and are waiting for approval. Only
        # reveal that if they supplied the right password for that signup.
        with get_db() as conn:
            su = conn.execute(
                "SELECT password_hash, status, refund_status FROM pending_signups WHERE username = ? "
                "ORDER BY id DESC LIMIT 1", (payload.username,)).fetchone()
        if su and verify_password(payload.password, su["password_hash"]):
            if su["refund_status"]:
                raise HTTPException(status.HTTP_403_FORBIDDEN, "Your payment is being refunded and this signup was cancelled.")
            if su["status"] == "paid":
                raise HTTPException(status.HTTP_403_FORBIDDEN, "Payment received. Your account is waiting for admin approval — you'll be able to sign in once it's approved.")
            if su["status"] == "pending":
                raise HTTPException(status.HTTP_403_FORBIDDEN, "Your payment hasn't been completed yet. Finish paying on the signup page, or sign up again.")
            if su["status"] == "rejected":
                raise HTTPException(status.HTTP_403_FORBIDDEN, "This signup was not approved. Contact your administrator.")
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid username or password")
    if not verify_password(payload.password, row["password_hash"]):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid username or password")
    if not row["is_active"]:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This account has been disabled")

    # Non-admin accounts must have an active, unexpired subscription. Accounts
    # created directly by an admin (via Create User) with no subscription row
    # at all are treated as admin-granted access and exempt from this check —
    # only accounts that came through the paid signup flow get enforced.
    if row["role"] != "ADMIN" and sub is not None:
        expired = sub["status"] != "active" or datetime.fromisoformat(sub["current_period_end"]) < datetime.utcnow()
        if expired:
            raise HTTPException(status.HTTP_402_PAYMENT_REQUIRED, "Your subscription has expired. Please renew to continue.")

    token = create_session(row["id"])
    log_action(row["id"], "LOGIN", f"user '{row['username']}' logged in")

    response.set_cookie(
        key="session_token", value=token, httponly=True,
        samesite="none", secure=True, max_age=12 * 3600, path="/",
    )
    return {"username": row["username"], "role": row["role"]}


@router.post("/logout")
def logout(response: Response, session_token: str | None = Cookie(default=None)):
    if session_token:
        destroy_session(session_token)
    response.delete_cookie("session_token", path="/")
    return {"ok": True}


@router.get("/me")
def me(session_token: str | None = Cookie(default=None)):
    return get_current_user(session_token)
