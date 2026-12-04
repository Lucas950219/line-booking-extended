from datetime import date, datetime
import hmac
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, UUID4

from reservations import MAX_PARTY_SIZE, PromptReply, ReservationBook, SplitOffer, TAIPEI_TIME


DIRECTORY = Path(__file__).resolve().parent / "dashboard"
PAGES_HEADERS = {
    "Cache-Control": "no-store",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "img-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
}


class ManualBooking(BaseModel):
    request_id: UUID4
    day: date
    time: str = Field(pattern=r"^[0-9]{2}:[0-9]{2}$")
    people: int = Field(ge=1, le=MAX_PARTY_SIZE)
    name: str = Field(default="", max_length=60)
    contact: str = Field(default="", max_length=254)


class ManualSplit(BaseModel):
    request_id: UUID4
    offer_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    groups: list[Annotated[int, Field(ge=1, le=4)]] = Field(min_length=2, max_length=12)


class RescheduleBooking(BaseModel):
    request_id: UUID4
    day: date
    time: str = Field(pattern=r"^[0-9]{2}:[0-9]{2}$")


class SimulatedTimeUpdate(BaseModel):
    datetime_value: str | None = Field(default=None, alias="datetime")

    model_config = {"populate_by_name": True}


def _has_key(request: Request, key: str | None) -> bool:
    scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
    return bool(key and scheme.lower() == "bearer" and hmac.compare_digest(supplied.encode("utf-8"), key.encode("utf-8")))


def _management_response(result: str | SplitOffer | PromptReply) -> JSONResponse:
    if isinstance(result, SplitOffer):
        return JSONResponse(
            {"message": result.text, "offer_id": result.offer_id, "options": result.options},
            headers=PAGES_HEADERS,
        )
    if isinstance(result, PromptReply):
        return JSONResponse({"message": result.text}, headers=PAGES_HEADERS)
    return JSONResponse({"message": result}, headers=PAGES_HEADERS)


def mount_dashboard(
    app: FastAPI,
    book: ReservationBook,
    access_key: str | None,
    site_origin: str | None,
    management_key: str | None,
) -> None:
    dashboard = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    if site_origin:
        dashboard.add_middleware(
            CORSMiddleware,
            allow_origins=[site_origin],
            allow_methods=["GET", "POST"],
            allow_headers=["Authorization", "Content-Type"],
        )

    # Local open mode: if no dashboard tokens are configured in .env, allow direct local access
    local_open_mode = not access_key and not management_key
    if management_key and management_key == access_key:
        management_key = None

    def require_manager(request: Request):
        if local_open_mode:
            return
        if not _has_key(request, management_key):
            raise HTTPException(status_code=403, detail="請使用店家管理連結。", headers=PAGES_HEADERS)

    @dashboard.get("/")
    def dashboard_page():
        return FileResponse(DIRECTORY / "index.html", headers=PAGES_HEADERS)

    @dashboard.get("/reservations")
    def daily_reservations(day: date, request: Request):
        can_manage = True if local_open_mode else _has_key(request, management_key)
        if not local_open_mode and not can_manage and not _has_key(request, access_key):
            return JSONResponse({"detail": "View link required"}, status_code=401, headers=PAGES_HEADERS)
        overview = book.dashboard_overview(day)
        overview["can_manage"] = can_manage
        overview["local_open_mode"] = local_open_mode
        return JSONResponse(overview, headers=PAGES_HEADERS)

    @dashboard.post("/manage/manual", dependencies=[Depends(require_manager)])
    def add_manual(booking: ManualBooking):
        return _management_response(
            book.add_manual(
                str(booking.request_id), booking.day, booking.time, booking.people, booking.contact, name=booking.name
            )
        )

    @dashboard.post("/manage/manual/choose", dependencies=[Depends(require_manager)])
    def choose_manual_split(selection: ManualSplit):
        return _management_response(
            book.choose_split(f"manual:{selection.request_id}", selection.offer_id, tuple(selection.groups))
        )

    @dashboard.post("/manage/seed-t04", dependencies=[Depends(require_manager)])
    def seed_t04():
        return JSONResponse(book.seed_t04_fill(), headers=PAGES_HEADERS)

    @dashboard.post("/manage/reset", dependencies=[Depends(require_manager)])
    def reset_data():
        return JSONResponse(book.reset_all_data(), headers=PAGES_HEADERS)

    @dashboard.post("/manage/sim-time", dependencies=[Depends(require_manager)])
    def update_sim_time(payload: SimulatedTimeUpdate):
        if not payload.datetime_value:
            result = book.reset_simulated_time()
            return JSONResponse(
                {"message": f"已恢復真實時間：{result['current_time']}", **result},
                headers=PAGES_HEADERS,
            )
        raw = payload.datetime_value.strip().replace(" ", "T")
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="時間格式請用 YYYY-MM-DDTHH:MM") from exc
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TAIPEI_TIME)
        result = book.set_simulated_time(dt)
        count = len(result["triggered_events"])
        msg = f"模擬時間已設為 {result['current_time']}（觸發 {count} 則通知）"
        return JSONResponse({"message": msg, **result}, headers=PAGES_HEADERS)

    @dashboard.post("/manage/reservations/{reference}/cancel", dependencies=[Depends(require_manager)])
    def cancel_booking(reference: str):
        return _management_response(book.cancel(reference))

    @dashboard.post("/manage/reservations/{reference}/reschedule", dependencies=[Depends(require_manager)])
    def move_booking(reference: str, change: RescheduleBooking):
        return _management_response(
            book.reschedule(reference, change.day.isoformat(), change.time, f"manual:{change.request_id}")
        )

    @dashboard.post("/manage/waitlist/{waitlist_id}/cancel", dependencies=[Depends(require_manager)])
    def cancel_waitlist(waitlist_id: str):
        return _management_response(book.cancel_waitlist(waitlist_id))

    @dashboard.post("/manage/holds/{waitlist_id}/confirm", dependencies=[Depends(require_manager)])
    def confirm_hold(waitlist_id: str):
        return _management_response(book.confirm_waitlist_hold(waitlist_id=waitlist_id))

    @dashboard.post("/manage/holds/{waitlist_id}/decline", dependencies=[Depends(require_manager)])
    def decline_hold(waitlist_id: str):
        return _management_response(book.decline_waitlist_hold(waitlist_id=waitlist_id))

    dashboard.mount("/assets", StaticFiles(directory=DIRECTORY / "assets"), name="dashboard_assets")
    app.mount("/dashboard", dashboard, name="dashboard")
