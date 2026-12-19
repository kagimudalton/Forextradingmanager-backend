from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from services.security import get_current_user
from services import alerts

router = APIRouter(tags=["alerts"])


class AlertPrefs(BaseModel):
    email_on: bool | None = None
    on_open: bool | None = None
    on_close: bool | None = None
    on_offline: bool | None = None
    on_limit: bool | None = None


@router.get("/alerts")
def get_alerts(user=Depends(get_current_user)):
    return alerts.get_prefs(user["id"])


@router.put("/alerts")
def put_alerts(payload: AlertPrefs, user=Depends(get_current_user)):
    return alerts.set_prefs(user["id"], {k: v for k, v in payload.dict().items() if v is not None})


@router.post("/alerts/telegram/link")
def telegram_link(user=Depends(get_current_user)):
    try:
        return alerts.start_link(user["id"])
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/alerts/telegram/check")
def telegram_check(user=Depends(get_current_user)):
    try:
        return alerts.check_link(user["id"])
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/alerts/telegram/unlink")
def telegram_unlink(user=Depends(get_current_user)):
    return alerts.unlink(user["id"])


@router.post("/alerts/test")
def alert_test(user=Depends(get_current_user)):
    ok = alerts.send(user["id"], "open", "🔔 QUANTIS test alert", "If you can read this, alerts are working.", force=True)
    if not ok:
        raise HTTPException(400, "No alert channel is connected yet — link Telegram or switch on email first.")
    return {"sent": True}
