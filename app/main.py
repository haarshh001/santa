"""FastAPI application and REST API for Santa AutoPlay multi-account GUI."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .client import ApiError
from .config import ADMIN_PASSWORD
from .manager import AccountManager

STATIC_DIR = Path(__file__).resolve().parent / "static"
SESSION_SECRET = secrets.token_hex(32)
COOKIE_NAME = "santa_auth"

manager = AccountManager()


def _sign_token(val: str) -> str:
    sig = hmac.new(SESSION_SECRET.encode(), val.encode(), hashlib.sha256).hexdigest()
    return f"{val}.{sig}"


def _verify_cookie(cookie: str | None) -> bool:
    if not ADMIN_PASSWORD:
        return True
    if not cookie or "." not in cookie:
        return False
    val, sig = cookie.rsplit(".", 1)
    expected = hmac.new(SESSION_SECRET.encode(), val.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected) and val == "ok"


def require_auth(request: Request) -> None:
    if not ADMIN_PASSWORD:
        return
    if not _verify_cookie(request.cookies.get(COOKIE_NAME)):
        raise HTTPException(status_code=401, detail="Authentication required")


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    manager.shutdown()


app = FastAPI(title="Santa AutoPlay Multi-Account", version="2.0.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class AuthLoginReq(BaseModel):
    password: str


class CreateAccountReq(BaseModel):
    label: str | None = None
    phone: str = ""
    token: str | None = None
    device_id: str | None = None
    mode: str = "balanced"
    proxy: str = ""
    custom_target: float | None = None
    custom_min: float | None = None
    custom_max: float | None = None
    cooldown_min: float | None = None
    cooldown_max: float | None = None
    max_rounds: int | None = None
    daily_limit: int | None = None
    target_balance: float | None = None
    target_points_gain: float | None = None
    max_duration_mins: float | None = None
    runs_per_hour: float | None = None
    points_per_hour: float | None = None


class UpdateAccountReq(BaseModel):
    label: str | None = None
    phone: str | None = None
    token: str | None = None
    mode: str | None = None
    proxy: str | None = None
    custom_target: float | None = None
    custom_min: float | None = None
    custom_max: float | None = None
    cooldown_min: float | None = None
    cooldown_max: float | None = None
    max_rounds: int | None = None
    daily_limit: int | None = None
    target_balance: float | None = None
    target_points_gain: float | None = None
    max_duration_mins: float | None = None
    runs_per_hour: float | None = None
    points_per_hour: float | None = None


class SendOtpReq(BaseModel):
    phone: str | None = None


class VerifyOtpReq(BaseModel):
    otp: str = Field(..., min_length=4, max_length=8)


class ImportBackupReq(BaseModel):
    accounts: list[dict[str, Any]]


@app.get("/")
def index() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {"ok": True, "service": "santa-autoplay"}


@app.get("/api/auth/status")
def auth_status(request: Request) -> dict[str, Any]:
    return {
        "auth_required": bool(ADMIN_PASSWORD),
        "authenticated": _verify_cookie(request.cookies.get(COOKIE_NAME)),
    }


@app.post("/api/auth/login")
def auth_login(body: AuthLoginReq, response: Response) -> dict[str, Any]:
    if not ADMIN_PASSWORD:
        return {"ok": True}
    if not hmac.compare_digest(body.password, ADMIN_PASSWORD):
        raise HTTPException(status_code=403, detail="Invalid password")
    response.set_cookie(
        key=COOKIE_NAME,
        value=_sign_token("ok"),
        httponly=True,
        samesite="lax",
        max_age=86400 * 7,
    )
    return {"ok": True}


@app.post("/api/auth/logout")
def auth_logout(response: Response) -> dict[str, Any]:
    response.delete_cookie(COOKIE_NAME)
    return {"ok": True}


@app.get("/api/state", dependencies=[Depends(require_auth)])
def get_state() -> dict[str, Any]:
    return manager.get_state()


@app.get("/api/accounts/{account_id}/logs", dependencies=[Depends(require_auth)])
def get_account_logs(account_id: str) -> dict[str, Any]:
    try:
        return {"logs": manager.get_account_logs(account_id)}
    except KeyError:
        raise HTTPException(status_code=404, detail="Account not found")


@app.post("/api/accounts", dependencies=[Depends(require_auth)])
def create_account(body: CreateAccountReq) -> dict[str, Any]:
    return {"account": manager.create_account(body.model_dump())}


@app.patch("/api/accounts/{account_id}", dependencies=[Depends(require_auth)])
def update_account(account_id: str, body: UpdateAccountReq) -> dict[str, Any]:
    try:
        payload = body.model_dump(exclude_unset=True)
        return {"account": manager.update_account(account_id, payload)}
    except KeyError:
        raise HTTPException(status_code=404, detail="Account not found")


@app.delete("/api/accounts/{account_id}", dependencies=[Depends(require_auth)])
def delete_account(account_id: str) -> dict[str, Any]:
    try:
        manager.delete_account(account_id)
        return {"ok": True}
    except KeyError:
        raise HTTPException(status_code=404, detail="Account not found")


@app.post("/api/accounts/{account_id}/otp", dependencies=[Depends(require_auth)])
def send_otp(account_id: str, body: SendOtpReq) -> dict[str, Any]:
    try:
        manager.send_otp(account_id, body.phone)
        return {"ok": True, "message": "OTP sent on WhatsApp"}
    except KeyError:
        raise HTTPException(status_code=404, detail="Account not found")
    except ApiError as exc:
        manager.log(account_id, f"OTP send failed: [{exc.code}] {exc.message}")
        raise HTTPException(status_code=400, detail=f"[{exc.code}] {exc.message}")


@app.post("/api/accounts/{account_id}/verify", dependencies=[Depends(require_auth)])
def verify_otp(account_id: str, body: VerifyOtpReq) -> dict[str, Any]:
    try:
        acc = manager.verify_otp(account_id, body.otp)
        return {"ok": True, "account": acc}
    except KeyError:
        raise HTTPException(status_code=404, detail="Account not found")
    except ApiError as exc:
        manager.log(account_id, f"OTP verify failed: [{exc.code}] {exc.message}")
        raise HTTPException(status_code=400, detail=f"[{exc.code}] {exc.message}")


@app.post("/api/accounts/{account_id}/refresh", dependencies=[Depends(require_auth)])
def refresh_account(account_id: str) -> dict[str, Any]:
    try:
        acc = manager.refresh_account(account_id)
        return {"ok": True, "account": acc}
    except KeyError:
        raise HTTPException(status_code=404, detail="Account not found")
    except ApiError as exc:
        raise HTTPException(status_code=400, detail=f"[{exc.code}] {exc.message}")


@app.post("/api/accounts/{account_id}/start", dependencies=[Depends(require_auth)])
def start_account(account_id: str) -> dict[str, Any]:
    try:
        acc = manager.start_account(account_id)
        return {"ok": True, "account": acc}
    except KeyError:
        raise HTTPException(status_code=404, detail="Account not found")
    except ApiError as exc:
        raise HTTPException(status_code=400, detail=f"[{exc.code}] {exc.message}")


@app.post("/api/accounts/{account_id}/stop", dependencies=[Depends(require_auth)])
def stop_account(account_id: str) -> dict[str, Any]:
    acc = manager.stop_account(account_id)
    if acc is None:
        raise HTTPException(status_code=404, detail="Account not found")
    return {"ok": True, "account": acc}


@app.post("/api/accounts/start-all", dependencies=[Depends(require_auth)])
def start_all() -> dict[str, Any]:
    started = manager.start_all()
    return {"ok": True, "started": started}


@app.post("/api/accounts/stop-all", dependencies=[Depends(require_auth)])
def stop_all() -> dict[str, Any]:
    manager.stop_all()
    return {"ok": True}


@app.post("/api/import-local", dependencies=[Depends(require_auth)])
def import_local() -> dict[str, Any]:
    count = manager.import_local_legacy()
    return {"ok": True, "imported": count}


@app.get("/api/export", dependencies=[Depends(require_auth)])
def export_backup() -> JSONResponse:
    return JSONResponse(
        content=manager.export_payload(),
        headers={"Content-Disposition": 'attachment; filename="santa_accounts_backup.json"'},
    )


@app.post("/api/import", dependencies=[Depends(require_auth)])
def import_backup(body: ImportBackupReq) -> dict[str, Any]:
    try:
        added = manager.import_payload(body.model_dump())
        return {"ok": True, "imported": added}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
