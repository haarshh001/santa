"""HTTP API client for FamePilot / Natural Ice Creams loyalty rewards."""

from __future__ import annotations

import base64
import json
import re
import time
from typing import Any

import requests

from .config import (
    ACTION_PLAY,
    ACTION_START,
    API_BASE,
    LOYALTY_DOMAIN,
    REQUEST_TIMEOUT,
    ROUTER_TREE,
    SITE_BASE,
    USER_AGENTS,
)


class ApiError(Exception):
    """Structured API error preserving FamePilot error code and HTTP status."""

    def __init__(
        self,
        code: str,
        message: str,
        status: int = 0,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retry_after = retry_after


def clean_phone(raw: str) -> str:
    """Normalize a phone number to a 10-digit Indian mobile number."""
    digits = "".join(c for c in raw if c.isdigit())
    if digits.startswith("91") and len(digits) == 12:
        digits = digits[2:]
    return digits


class FamePilotClient:
    """Per-account HTTP client with retries, rate-limit backoff, and proxy support."""

    def __init__(
        self,
        device_id: str,
        token: str | None = None,
        user_agent: str | None = None,
        proxy: str | None = None,
    ) -> None:
        self.device_id = device_id
        self.token = token or ""
        self.user_agent = user_agent or USER_AGENTS[0]
        self.session = requests.Session()
        self.session.headers.update(
            {
                "Content-Type": "application/json",
                "X-Loyalty-Domain": LOYALTY_DOMAIN,
                "Accept": "application/json",
                "Origin": f"https://{LOYALTY_DOMAIN}",
                "Referer": f"https://{LOYALTY_DOMAIN}/",
                "User-Agent": self.user_agent,
                "X-Device-Id": self.device_id,
            }
        )
        if self.token:
            self.session.headers["Authorization"] = f"Bearer {self.token}"
        if proxy:
            self.session.proxies.update({"http": proxy, "https": proxy})

    def set_token(self, token: str | None) -> None:
        self.token = token or ""
        if self.token:
            self.session.headers["Authorization"] = f"Bearer {self.token}"
        else:
            self.session.headers.pop("Authorization", None)

    def request(
        self,
        path: str,
        method: str = "GET",
        body: dict[str, Any] | None = None,
        retries: int = 3,
    ) -> Any:
        url = API_BASE + path.lstrip("/")
        last_err: ApiError | None = None

        for attempt in range(retries):
            try:
                resp = self.session.request(
                    method,
                    url,
                    json=body if body is not None else None,
                    timeout=REQUEST_TIMEOUT,
                )
            except requests.RequestException as exc:
                last_err = ApiError("network", str(exc), 0)
                if attempt < retries - 1:
                    time.sleep(1.2 * (attempt + 1))
                continue

            if resp.status_code == 429:
                retry_after_hdr = resp.headers.get("Retry-After")
                retry_after = float(retry_after_hdr) if retry_after_hdr and retry_after_hdr.replace(".", "", 1).isdigit() else None
                detail = ""
                try:
                    j = resp.json()
                    if isinstance(j, dict):
                        detail = str(j.get("message") or j.get("detail") or j.get("error") or "")
                        if retry_after is None and j.get("retry_after") is not None:
                            retry_after = float(j["retry_after"])
                except Exception:
                    detail = resp.text[:140].strip()
                msg = detail or f"HTTP 429 Rate Limited"
                if retry_after:
                    msg = f"{msg} (Retry-After: {retry_after:.0f}s)"
                raise ApiError("rate_limited", msg, 429, retry_after=retry_after)

            try:
                data = resp.json()
            except Exception:
                # Handle base64-encoded JSON fallback if returned by home/
                if path.startswith("home") and resp.ok:
                    try:
                        decoded = base64.b64decode(resp.text.strip()).decode("utf-8")
                        data = json.loads(decoded)
                    except Exception:
                        data = None
                else:
                    data = None

                if data is None:
                    if resp.status_code >= 500 and attempt < retries - 1:
                        last_err = ApiError("server", f"HTTP {resp.status_code}", resp.status_code)
                        time.sleep(1.2 * (attempt + 1))
                        continue
                    raise ApiError(
                        "bad_response",
                        f"HTTP {resp.status_code}: {resp.text[:160]}",
                        resp.status_code,
                    )

            if not isinstance(data, dict) or not data.get("success"):
                d = data if isinstance(data, dict) else {}
                code = str(d.get("code") or d.get("error_code") or f"http_{resp.status_code}")
                msg = (
                    d.get("message")
                    or d.get("detail")
                    or d.get("error")
                    or d.get("msg")
                    or d.get("errors")
                )
                if not msg:
                    msg = f"HTTP {resp.status_code}: {json.dumps(data)[:220]}"
                raise ApiError(code, str(msg), resp.status_code)

            return data.get("data")

        raise last_err or ApiError("unknown", "request failed")

    def send_otp(self, phone: str) -> Any:
        cleaned = clean_phone(phone)
        if len(cleaned) != 10:
            raise ApiError("invalid_phone", "Phone number must be 10 digits", 400)
        return self.request("otp/", "POST", {"phone": cleaned})

    def verify_otp(self, phone: str, otp: str) -> str:
        cleaned_phone = clean_phone(phone)
        cleaned_otp = "".join(c for c in otp if c.isdigit())
        if len(cleaned_phone) != 10:
            raise ApiError("invalid_phone", "Phone number must be 10 digits", 400)
        if len(cleaned_otp) != 4:
            raise ApiError("invalid_otp", "OTP must be 4 digits", 400)

        data = self.request(
            "verify/",
            "POST",
            {"phone": cleaned_phone, "otp": cleaned_otp, "consent": True},
        )
        token = data.get("token") if isinstance(data, dict) else None
        if not token:
            raise ApiError("no_token", "Verification succeeded but no token returned", 500)
        self.set_token(token)
        return token

    def fetch_home(self) -> dict[str, Any]:
        data = self.request("home/", "GET")
        return data if isinstance(data, dict) else {}

    def start_game(self) -> dict[str, Any]:
        return self.start_game_v2()

    def play_game(self, payload: dict[str, Any]) -> dict[str, Any]:
        return self.play_game_v2(payload)

    def _game_headers(self, action: str) -> dict[str, str]:
        return {
            "Host": LOYALTY_DOMAIN,
            "next-action": action,
            "next-router-state-tree": ROUTER_TREE,
            "User-Agent": self.user_agent,
            "Accept": "text/x-component",
            "Content-Type": "text/plain;charset=UTF-8",
            "Origin": SITE_BASE,
            "Referer": f"{SITE_BASE}/play/game",
            "X-Requested-With": "mark.via.gp",
            "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Dest": "empty",
            "Accept-Language": "en-IN,en-US;q=0.9,en;q=0.8",
            "Cookie": f"loyalty_device={self.device_id}; loyalty_token={self.token}",
        }

    @staticmethod
    def _parse_rsc_data(text: str) -> dict[str, Any] | None:
        for line in text.splitlines():
            m = re.match(r"^\d+:(.*)$", line)
            if not m:
                continue
            try:
                obj = json.loads(m.group(1))
                if isinstance(obj, dict) and "ok" in obj:
                    return obj
            except Exception:
                pass
        return None

    def _v2_action(self, action: str, body_bytes: bytes, timeout: int = 25) -> dict[str, Any]:
        try:
            resp = requests.post(
                f"{SITE_BASE}/play/game",
                data=body_bytes,
                headers=self._game_headers(action),
                proxies=self.session.proxies or None,
                timeout=timeout,
            )
        except requests.RequestException as exc:
            raise ApiError("network", str(exc), 0)

        obj = self._parse_rsc_data(resp.text)
        if not obj:
            raise ApiError(
                f"http_{resp.status_code}",
                f"Invalid RSC response (HTTP {resp.status_code}): {resp.text[:160]}",
                resp.status_code,
            )

        if not obj.get("ok"):
            code = str(obj.get("code") or f"http_{resp.status_code}")
            msg = str(obj.get("message") or code)
            ra = obj.get("retryAfter")
            retry_after = float(ra) if ra is not None else None
            status = 429 if ("hour" in msg.lower() or "limit" in msg.lower() or retry_after) else (resp.status_code or 400)
            if "token" in code.lower() or "auth" in code.lower() or "expired" in msg.lower():
                status = 401
            raise ApiError(code, msg, status, retry_after=retry_after)

        data = obj.get("data")
        return data if isinstance(data, dict) else {}

    def start_game_v2(self) -> dict[str, Any]:
        return self._v2_action(ACTION_START, b"[]", timeout=20)

    def play_game_v2(self, payload: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps([payload], separators=(",", ":")).encode("utf-8")
        return self._v2_action(ACTION_PLAY, body, timeout=30)
