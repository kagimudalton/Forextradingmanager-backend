from datetime import datetime, timedelta

from fastapi import APIRouter, Cookie, Depends, HTTPException
from pydantic import BaseModel

from services import notify
from services.security import get_current_user, hash_password
from services.mt5_connector import connector
from db.database import get_db, log_action

router = APIRouter(tags=["admin"])

PLAN_DURATION_DAYS = {"monthly": 30, "yearly": 365}


def _admin_only(session_token: str | None = Cookie(default=None)):
    user = get_current_user(session_token)
    if user["role"] != "ADMIN":
        raise HTTPException(403, "Admin role required")
    return user


class CreateUserRequest(BaseModel):
    username: str
    password: str
    role: str = "TRADER"


@router.post("/users/create")
def create_user(payload: CreateUserRequest, admin=Depends(_admin_only)):
    if payload.role not in ("ADMIN", "TRADER", "VIEWER"):
        raise HTTPException(400, "Invalid role")
    with get_db() as conn:
        if conn.execute("SELECT id FROM users WHERE username = ?", (payload.username,)).fetchone():
            raise HTTPException(400, "Username already exists")
        cur = conn.execute(
            "INSERT INTO users (username, password_hash, role) VALUES (?, ?, ?)",
            (payload.username, hash_password(payload.password), payload.role),
        )
        new_id = cur.lastrowid
        conn.execute("INSERT INTO settings (user_id, risk_percent, max_trades) VALUES (?, 1.0, 5)", (new_id,))
    log_action(admin["id"], "USER_CREATE", f"created '{payload.username}' as {payload.role}")
    return {"id": new_id, "username": payload.username, "role": payload.role}


@router.get("/users")
def list_users(admin=Depends(_admin_only)):
    with get_db() as conn:
        rows = conn.execute("SELECT id, username, role, is_active, created_at FROM users ORDER BY id").fetchall()
    return [dict(r) for r in rows]


@router.delete("/users/{user_id}")
def delete_user(user_id: int, admin=Depends(_admin_only)):
    if user_id == admin["id"]:
        raise HTTPException(400, "Cannot delete your own account")
    with get_db() as conn:
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
    log_action(admin["id"], "USER_DELETE", f"deleted user_id={user_id}")
    return {"ok": True}


@router.post("/users/{user_id}/disable")
def disable_user(user_id: int, admin=Depends(_admin_only)):
    with get_db() as conn:
        conn.execute("UPDATE users SET is_active = 0 WHERE id = ?", (user_id,))
    log_action(admin["id"], "USER_DISABLE", f"disabled user_id={user_id}")
    return {"ok": True}


@router.post("/users/{user_id}/enable")
def enable_user(user_id: int, admin=Depends(_admin_only)):
    with get_db() as conn:
        conn.execute("UPDATE users SET is_active = 1 WHERE id = ?", (user_id,))
    log_action(admin["id"], "USER_ENABLE", f"enabled user_id={user_id}")
    return {"ok": True}


@router.get("/logs")
def logs(limit: int = 100, admin=Depends(_admin_only)):
    with get_db() as conn:
        rows = conn.execute(
            "SELECT l.id, l.action, l.detail, l.timestamp, u.username FROM logs l "
            "LEFT JOIN users u ON u.id = l.user_id ORDER BY l.timestamp DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(r) for r in rows]


@router.get("/mt5-status")
def mt5_status(admin=Depends(_admin_only)):
    if connector.mode == "bridge":
        connector._bridge_label()
    return {"connected": connector.connected, "mock_mode": connector.mock_mode, "server": connector.server or "N/A"}


# ---------------------------------------------------------------------------
# Pending signups (the payment -> admin approval flow)
# ---------------------------------------------------------------------------

@router.get("/pending-signups")
def list_pending_signups(admin=Depends(_admin_only)):
    with get_db() as conn:
        rows = conn.execute(
            "SELECT id, email, username, plan, status, created_at, paid_at, approved_at, refund_status, "
            "(pesapal_order_tracking_id IS NOT NULL AND pesapal_order_tracking_id != '') AS has_payment "
            "FROM pending_signups ORDER BY created_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


@router.post("/pending-signups/{signup_id}/approve")
def approve_signup(signup_id: int, admin=Depends(_admin_only)):
    with get_db() as conn:
        row = conn.execute("SELECT * FROM pending_signups WHERE id = ?", (signup_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Signup request not found")
        if row["status"] == "approved":
            raise HTTPException(400, "Already approved")
        if row["status"] != "paid":
            raise HTTPException(400, "This request has not been paid yet — cannot approve")
        if conn.execute("SELECT id FROM users WHERE username = ?", (row["username"],)).fetchone():
            raise HTTPException(400, "A user with this username already exists")

        cur = conn.execute(
            "INSERT INTO users (username, email, password_hash, role) VALUES (?, ?, ?, 'TRADER')",
            (row["username"], row["email"], row["password_hash"]),
        )
        new_user_id = cur.lastrowid
        conn.execute("INSERT INTO settings (user_id, risk_percent, max_trades) VALUES (?, 1.0, 5)", (new_user_id,))

        period_end = (datetime.utcnow() + timedelta(days=PLAN_DURATION_DAYS.get(row["plan"], 30))).isoformat()
        conn.execute(
            "INSERT INTO subscriptions (user_id, plan, status, current_period_end) VALUES (?, ?, 'active', ?)",
            (new_user_id, row["plan"], period_end),
        )
        conn.execute(
            "UPDATE pending_signups SET status = 'approved', approved_at = datetime('now') WHERE id = ?",
            (signup_id,),
        )

    log_action(admin["id"], "SIGNUP_APPROVED", f"approved '{row['username']}' ({row['plan']} plan)")
    notify.account_approved(row["email"], row["username"])
    return {"ok": True, "user_id": new_user_id}


@router.post("/pending-signups/{signup_id}/reject")
def reject_signup(signup_id: int, admin=Depends(_admin_only)):
    with get_db() as conn:
        row = conn.execute("SELECT * FROM pending_signups WHERE id = ?", (signup_id,)).fetchone()
        if not row:
            raise HTTPException(404, "Signup request not found")
        conn.execute("UPDATE pending_signups SET status = 'rejected' WHERE id = ?", (signup_id,))
    log_action(admin["id"], "SIGNUP_REJECTED", f"rejected '{row['username']}'")
    return {"ok": True}


@router.post("/pending-signups/{signup_id}/refund")
def refund_signup(signup_id: int, admin=Depends(_admin_only)):
    """Refund a signup's payment in full via Pesapal, to the wallet it came
    from. Allowed for signups that haven't been approved into an account."""
    from services import pesapal  # local import: keeps admin routes loading even if Pesapal is unconfigured
    with get_db() as conn:
        row = conn.execute("SELECT * FROM pending_signups WHERE id = ?", (signup_id,)).fetchone()
    if not row:
        raise HTTPException(404, "Signup request not found")
    if row["status"] == "approved":
        raise HTTPException(400, "This signup was already approved into an account — it can't be refunded from here")
    if row["refund_status"]:
        raise HTTPException(400, "A refund was already requested for this payment (Pesapal allows one per payment)")
    tracking = row["pesapal_order_tracking_id"]
    if not tracking:
        raise HTTPException(400, "No Pesapal payment is attached to this signup")

    try:
        res = pesapal.request_refund(tracking, admin["username"], f"QUANTIS signup refund ({row['username']})")
    except pesapal.PesapalError as e:
        raise HTTPException(402, f"Refund not accepted: {e}")

    with get_db() as conn:
        conn.execute(
            "UPDATE pending_signups SET refund_status = 'requested', refunded_at = datetime('now'), "
            "status = 'rejected' WHERE id = ?", (signup_id,))
    log_action(admin["id"], "SIGNUP_REFUND",
               f"refund of {res['amount']:.0f} requested for '{row['username']}' (code {res['confirmation_code']})")
    notify.refund_requested(row["email"], row["username"], res["amount"])
    return {"ok": True, "amount": res["amount"], "message": res["message"]}
