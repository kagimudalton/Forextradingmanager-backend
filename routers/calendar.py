from fastapi import APIRouter, Cookie, Depends

from services.security import get_current_user
from services import economic_calendar

router = APIRouter(tags=["calendar"])


def _auth(session_token: str | None = Cookie(default=None)):
    return get_current_user(session_token)


@router.get("/calendar/upcoming")
def upcoming_events(days: int = 7, user=Depends(_auth)):
    days = min(max(days, 1), 30)
    return economic_calendar.get_upcoming_events(days=days)
