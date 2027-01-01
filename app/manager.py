"""Multi-account state persistence, worker threads, and log management."""

from __future__ import annotations

import copy
import datetime
import json
import os
import random
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any

from .client import ApiError, FamePilotClient, clean_phone
from .config import DATA_DIR, MODES, PROJECT_ROOT, STATE_FILE, USER_AGENTS
from .simulator import decode_session_timing, merge_game_cfg, play_v2_sim


def _now_str() -> str:
    return datetime.datetime.now().strftime("%H:%M:%S")


def _iso_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def compute_next_hour_wait(rng: random.Random, min_jitter: float = 20.0, max_jitter: float = 180.0) -> tuple[float, str]:
    """Return (seconds_to_wait, resume_clock_str) until next hour + random jitter."""
    now = datetime.datetime.now()
    next_hour = now.replace(minute=0, second=0, microsecond=0) + datetime.timedelta(hours=1)
    jitter = rng.uniform(min_jitter, max_jitter)
    resume_at = next_hour + datetime.timedelta(seconds=jitter)
    wait_sec = max(5.0, (resume_at - now).total_seconds())
    return wait_sec, resume_at.strftime("%H:%M:%S")


def _mask_token(token: str) -> str:
    if not token:
        return ""
    if len(token) <= 14:
        return "***"
    return f"{token[:6]}...{token[-6:]}"


def _default_stats() -> dict[str, Any]:
    return {
        "plays_done": 0,
        "wins": 0,
        "errors": 0,
        "total_score": 0.0,
        "points_earned": 0.0,
        "balance": None,
        "plays_today": None,
        "best_score": None,
        "last_score": None,
        "last_play_at": None,
    }


class AccountWorker(threading.Thread):
    """Background worker thread running Santa Catch rounds for a single account."""

    def __init__(self, manager: AccountManager, account_id: str) -> None:
        super().__init__(daemon=True, name=f"worker-{account_id}")
        self.manager = manager
        self.account_id = account_id
        self.stop_event = threading.Event()

    def stop(self) -> None:
        self.stop_event.set()

    def run(self) -> None:
        rng = random.Random()
        extra_wait = 0.0
        session_rounds = 0

        acc = self.manager.get_account_raw(self.account_id)
        if not acc:
            return

        client = FamePilotClient(
            device_id=acc["device_id"],
            token=acc.get("token"),
            user_agent=acc.get("user_agent"),
            proxy=acc.get("proxy") or None,
        )

        self.manager.set_runtime(
            self.account_id,
            status="running",
            last_error=None,
            next_action_at=None,
            started_at=time.time(),
            session_runs=0,
            session_points=0.0,
        )
        self.manager.log(self.account_id, f"Worker started (mode: {acc.get('mode', 'balanced')})")

        # Initial home check to sync balance and validate token
        try:
            home = client.fetch_home()
            self.manager.update_home_stats(self.account_id, home)
        except ApiError as exc:
            if exc.status in (401, 403) or exc.code == "token_invalid":
                self.manager.handle_token_expired(self.account_id, exc.message)
                return
            self.manager.log(self.account_id, f"Home sync warning: [{exc.code}] {exc.message}")

        try:
            while not self.stop_event.is_set():
                try:
                    acc = self.manager.get_account_raw(self.account_id)
                    if not acc:
                        break

                    max_rounds = acc.get("max_rounds")
                    if max_rounds is not None and max_rounds > 0 and session_rounds >= max_rounds:
                        self.manager.log(self.account_id, f"Reached max runs ({max_rounds}), stopping.")
                        self.manager.set_runtime(self.account_id, status="idle", next_action_at=None)
                        break

                    daily_limit = acc.get("daily_limit")
                    plays_today = acc["stats"].get("plays_today")
                    if daily_limit is not None and daily_limit > 0 and plays_today is not None and int(plays_today) >= int(daily_limit):
                        self.manager.log(self.account_id, f"Reached daily limit ({plays_today}/{daily_limit}), stopping.")
                        self.manager.set_runtime(self.account_id, status="idle", next_action_at=None)
                        break

                    target_bal = acc.get("target_balance")
                    cur_bal = acc["stats"].get("balance")
                    if target_bal is not None and cur_bal is not None and float(cur_bal) >= float(target_bal):
                        self.manager.log(self.account_id, f"Reached target balance ({cur_bal} >= {target_bal}), stopping.")
                        self.manager.set_runtime(self.account_id, status="idle", next_action_at=None)
                        break

                    target_gain = acc.get("target_points_gain")
                    sess_pts = float(acc["runtime"].get("session_points") or 0.0)
                    if target_gain is not None and target_gain > 0 and sess_pts >= float(target_gain):
                        self.manager.log(self.account_id, f"Reached session points goal (+{sess_pts} >= +{target_gain}), stopping.")
                        self.manager.set_runtime(self.account_id, status="idle", next_action_at=None)
                        break

                    max_mins = acc.get("max_duration_mins")
                    started_at = acc["runtime"].get("started_at")
                    if max_mins is not None and max_mins > 0 and started_at is not None:
                        if (time.time() - float(started_at)) >= float(max_mins) * 60.0:
                            self.manager.log(self.account_id, f"Reached max duration ({max_mins}m), stopping.")
                            self.manager.set_runtime(self.account_id, status="idle", next_action_at=None)
                            break

                    # Check exact hourly_limit from home/ if available
                    try:
                        home = client.fetch_home()
                        self.manager.update_home_stats(self.account_id, home)
                        sc = home.get("santa_catch") or {}
                        hl = sc.get("hourly_limit") or {}
                        left_p = hl.get("plays_left")
                        ra = int(hl.get("retry_after_seconds") or 0)
                        resets_at = hl.get("resets_at")
                        if hl.get("enabled") and (left_p == 0 or ra > 0):
                            if ra <= 0 and resets_at:
                                try:
                                    dt = datetime.datetime.fromisoformat(resets_at)
                                    ra = max(0, int((dt.astimezone(datetime.timezone.utc) - datetime.datetime.now(datetime.timezone.utc)).total_seconds()))
                                except Exception:
                                    pass
                            if ra > 0:
                                wait_hr = ra + rng.uniform(15.0, 90.0)
                            else:
                                wait_hr, _ = compute_next_hour_wait(rng)
                            resume_dt = datetime.datetime.now() + datetime.timedelta(seconds=wait_hr)
                            self.manager.log(
                                self.account_id,
                                f"Hourly limit (0/{hl.get('max', 10)} left). Idling until {resume_dt.strftime('%H:%M:%S')}",
                            )
                            self.manager.set_runtime(self.account_id, status="cooling_down", next_action_at=time.time() + wait_hr)
                            if self.stop_event.wait(wait_hr):
                                break
                            continue
                    except ApiError as exc:
                        if exc.status in (401, 403) or exc.code == "token_invalid":
                            self.manager.handle_token_expired(self.account_id, exc.message)
                            break

                    session_rounds += 1
                    round_started_at = time.time()
                    self.manager.set_runtime(self.account_id, current_round=session_rounds, status="running")

                    try:
                        start_data = client.start_game()
                    except ApiError as exc:
                        session_rounds = max(0, session_rounds - 1)
                        self.manager.bump_error(self.account_id, f"Start failed: [{exc.code}] {exc.message}")
                        if exc.status in (401, 403) or exc.code == "token_invalid":
                            self.manager.handle_token_expired(self.account_id, exc.message)
                            break
                        if exc.code in ("already_played", "draw_closed", "no_open_draw"):
                            self.manager.set_runtime(self.account_id, status="stopped", last_error=exc.message, next_action_at=None)
                            break

                        msg_low = exc.message.lower()
                        if exc.status == 429 and ("hour" in msg_low or "limit" in msg_low or "next plays from" in msg_low):
                            if exc.retry_after and exc.retry_after > 0:
                                wait_err = exc.retry_after + rng.uniform(15.0, 90.0)
                                resume_str = (datetime.datetime.now() + datetime.timedelta(seconds=wait_err)).strftime("%H:%M:%S")
                            else:
                                wait_err, resume_str = compute_next_hour_wait(rng)
                            self.manager.log(
                                self.account_id,
                                f"Hourly limit hit. Idling until {resume_str} (~{int(wait_err // 60)}m {int(wait_err % 60)}s)",
                            )
                        else:
                            wait_err = (exc.retry_after + 2.0) if (exc.status == 429 and exc.retry_after) else (60.0 if exc.status == 429 else 5.0)
                        self.manager.set_runtime(self.account_id, status="cooling_down", next_action_at=time.time() + wait_err)
                        if self.stop_event.wait(wait_err):
                            break
                        continue

                    session_tok = start_data.get("session")
                    seed_val = start_data.get("seed")
                    if not session_tok or seed_val is None:
                        self.manager.bump_error(self.account_id, "Start failed: missing session or seed")
                        if self.stop_event.wait(3.0):
                            break
                        continue

                    seconds = float(start_data.get("seconds") or 30)
                    tick_rate = int(start_data.get("tick_rate") or 60)
                    gver = int(start_data.get("game_version") or 2)
                    cfg = start_data.get("config")

                    t_sim0 = time.monotonic()
                    mode = acc.get("mode", "balanced")
                    sim_obj = play_v2_sim(
                        seed=int(seed_val),
                        seconds=seconds,
                        tick_rate=tick_rate,
                        config=cfg,
                        mode=mode,
                        custom_target=acc.get("custom_target"),
                        custom_min=acc.get("custom_min"),
                        custom_max=acc.get("custom_max"),
                    )
                    sim_res = sim_obj.results()
                    sim_elapsed = time.monotonic() - t_sim0

                    wait = max(0.8, (seconds + 2.0 + extra_wait) - sim_elapsed)

                    self.manager.set_runtime(
                        self.account_id,
                        status="running",
                        next_action_at=time.time() + wait,
                    )
                    self.manager.log(
                        self.account_id,
                        f"Round #{session_rounds} playing ({seconds:.0f}s, wait {wait:.1f}s, sim={sim_res['score']}, moves={len(sim_obj.moves)})",
                    )

                    if self.stop_event.wait(wait):
                        break

                    payload = {
                        **sim_res,
                        "session": session_tok,
                        "game_version": gver,
                        "trace": {"v": 1, "moves": sim_obj.moves},
                    }

                    try:
                        play_res = client.play_game(payload)
                        pts = play_res.get("points") if isinstance(play_res, dict) else None
                        raw_score = play_res.get("score") if isinstance(play_res, dict) else None
                        final_score = float(raw_score if raw_score is not None else sim_res["score"])
                        self.manager.record_play_success(self.account_id, final_score, float(pts or 0))
                        pts_msg = f" | +{pts} pts" if pts is not None else ""
                        self.manager.log(
                            self.account_id,
                            f"Round #{session_rounds} OK | score={final_score}{pts_msg}",
                        )
                        if session_rounds % 5 == 0:
                            try:
                                home = client.fetch_home()
                                self.manager.update_home_stats(self.account_id, home)
                            except ApiError:
                                pass
                    except ApiError as exc:
                        self.manager.bump_error(self.account_id, f"Play failed: [{exc.code}] {exc.message}")
                        if exc.status in (401, 403) or exc.code == "token_invalid":
                            self.manager.handle_token_expired(self.account_id, exc.message)
                            break
                        if exc.code == "too_fast":
                            extra_wait += 5.0
                            self.manager.log(self.account_id, f"Adjusted extra_wait to +{extra_wait:.1f}s")
                        if exc.code in ("already_played", "draw_closed", "no_open_draw"):
                            self.manager.set_runtime(self.account_id, status="stopped", last_error=exc.message, next_action_at=None)
                            break
                        if exc.status == 429:
                            wait_429 = (exc.retry_after + 2.0) if exc.retry_after else 60.0
                            self.manager.set_runtime(self.account_id, status="cooling_down", next_action_at=time.time() + wait_429)
                            if self.stop_event.wait(wait_429):
                                break
                            continue

                    # Cooldown between rounds (respecting runs_per_hour, points_per_hour, and mode/custom bounds)
                    acc = self.manager.get_account_raw(self.account_id)
                    if not acc:
                        break
                    preset = MODES.get(acc.get("mode", "balanced"), MODES["balanced"])
                    cd_min = float(acc["cooldown_min"]) if acc.get("cooldown_min") is not None else float(preset["cooldown_min"])
                    cd_max = float(acc["cooldown_max"]) if acc.get("cooldown_max") is not None else float(preset["cooldown_max"])
                    if cd_max < cd_min:
                        cd_max = cd_min
                    cooldown = rng.uniform(cd_min, cd_max)

                    round_elapsed = max(0.0, time.time() - round_started_at)
                    rph = acc.get("runs_per_hour")
                    if rph is not None and float(rph) > 0:
                        target_cycle = 3600.0 / float(rph)
                        needed_cd = max(0.0, target_cycle - round_elapsed) * rng.uniform(0.92, 1.08)
                        cooldown = max(cooldown, needed_cd)

                    pph = acc.get("points_per_hour")
                    if pph is not None and float(pph) > 0:
                        sess_pts = float(acc["runtime"].get("session_points") or 0.0)
                        sess_runs = max(1, int(acc["runtime"].get("session_runs") or 1))
                        avg_pts = sess_pts / sess_runs if sess_pts > 0 else 10.0
                        target_cycle = (avg_pts * 3600.0) / float(pph)
                        needed_cd = max(0.0, target_cycle - round_elapsed) * rng.uniform(0.92, 1.08)
                        cooldown = max(cooldown, needed_cd)

                    if cooldown > 0.2:
                        self.manager.set_runtime(
                            self.account_id,
                            status="cooling_down",
                            next_action_at=time.time() + cooldown,
                        )
                        self.manager.log(self.account_id, f"Cooldown {cooldown:.1f}s...")
                        if self.stop_event.wait(cooldown):
                            break
                except Exception as exc:
                    self.manager.bump_error(self.account_id, f"Unexpected worker error: {exc!r}")
                    self.manager.set_runtime(self.account_id, status="cooling_down", next_action_at=time.time() + 10.0)
                    if self.stop_event.wait(10.0):
                        break
        finally:
            cur = self.manager.get_account_raw(self.account_id)
            if cur:
                st = cur["runtime"]["status"]
                if st in ("running", "cooling_down", "stopping"):
                    new_st = "needs_login" if not cur.get("token") else "idle"
                    self.manager.set_runtime(self.account_id, status=new_st, next_action_at=None)
            self.manager.log(self.account_id, "Worker stopped.")
            self.manager.cleanup_worker(self.account_id, self)


class AccountManager:
    """Thread-safe manager for accounts, persistence, logs, and worker lifecycle."""

    def __init__(self, state_file: Path | None = None) -> None:
        self.state_file = state_file or STATE_FILE
        self._lock = threading.RLock()
        self._accounts: dict[str, dict[str, Any]] = {}
        self._workers: dict[str, AccountWorker] = {}
        self._logs: deque[dict[str, Any]] = deque(maxlen=400)
        self._account_logs: dict[str, deque[dict[str, Any]]] = {}
        self._load_initial()

    def _load_initial(self) -> None:
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        loaded = False
        if self.state_file.exists():
            try:
                raw = json.loads(self.state_file.read_text(encoding="utf-8"))
                self._ingest_accounts_list(raw.get("accounts", []))
                loaded = True
            except Exception as exc:
                self.log(None, f"Failed to load {self.state_file.name}: {exc}")

        if not loaded:
            seed_env = os.environ.get("ACCOUNTS_SEED_JSON", "").strip()
            if seed_env:
                try:
                    raw = json.loads(seed_env)
                    items = raw if isinstance(raw, list) else raw.get("accounts", [])
                    self._ingest_accounts_list(items)
                    self._save()
                    self.log(None, f"Seeded {len(self._accounts)} account(s) from ACCOUNTS_SEED_JSON")
                except Exception as exc:
                    self.log(None, f"Failed to parse ACCOUNTS_SEED_JSON: {exc}")

    def _ingest_accounts_list(self, items: list[dict[str, Any]]) -> None:
        for item in items:
            if not isinstance(item, dict):
                continue
            acc = self._normalize_account(item)
            self._accounts[acc["id"]] = acc
            self._account_logs.setdefault(acc["id"], deque(maxlen=200))

    def _normalize_account(self, raw: dict[str, Any]) -> dict[str, Any]:
        acc_id = str(raw.get("id") or uuid.uuid4().hex[:8])
        stats = _default_stats()
        if isinstance(raw.get("stats"), dict):
            stats.update(raw["stats"])
        token = raw.get("token") or ""
        return {
            "id": acc_id,
            "label": str(raw.get("label") or f"Account {acc_id[:4]}"),
            "phone": clean_phone(str(raw.get("phone") or "")),
            "device_id": str(raw.get("device_id") or str(uuid.uuid4())),
            "token": token,
            "user_agent": str(raw.get("user_agent") or random.choice(USER_AGENTS)),
            "proxy": str(raw.get("proxy") or ""),
            "mode": str(raw.get("mode") or "balanced") if raw.get("mode") in MODES else "balanced",
            "custom_target": raw.get("custom_target"),
            "custom_min": raw.get("custom_min"),
            "custom_max": raw.get("custom_max"),
            "cooldown_min": raw.get("cooldown_min"),
            "cooldown_max": raw.get("cooldown_max"),
            "max_rounds": raw.get("max_rounds"),
            "daily_limit": raw.get("daily_limit"),
            "target_balance": raw.get("target_balance"),
            "target_points_gain": raw.get("target_points_gain"),
            "max_duration_mins": raw.get("max_duration_mins"),
            "runs_per_hour": raw.get("runs_per_hour"),
            "points_per_hour": raw.get("points_per_hour"),
            "created_at": raw.get("created_at") or _iso_now(),
            "stats": stats,
            "runtime": {
                "status": "idle" if token else "needs_login",
                "last_error": None,
                "current_round": 0,
                "next_action_at": None,
                "started_at": None,
                "session_runs": 0,
                "session_points": 0.0,
            },
        }

    def _save(self) -> None:
        with self._lock:
            serializable = []
            for acc in self._accounts.values():
                item = copy.deepcopy(acc)
                item.pop("runtime", None)
                serializable.append(item)
            payload = {"version": 1, "accounts": serializable}
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            os.replace(tmp, self.state_file)

    def log(self, account_id: str | None, message: str) -> None:
        with self._lock:
            label = self._accounts[account_id]["label"] if account_id and account_id in self._accounts else "SYSTEM"
            entry = {
                "ts": _now_str(),
                "account_id": account_id,
                "label": label,
                "message": message,
            }
            self._logs.append(entry)
            if account_id:
                buf = self._account_logs.setdefault(account_id, deque(maxlen=200))
                buf.append(entry)

    def get_account_raw(self, account_id: str) -> dict[str, Any] | None:
        with self._lock:
            acc = self._accounts.get(account_id)
            return copy.deepcopy(acc) if acc else None

    def set_runtime(self, account_id: str, **kwargs: Any) -> None:
        with self._lock:
            acc = self._accounts.get(account_id)
            if not acc:
                return
            acc["runtime"].update(kwargs)

    def handle_token_expired(self, account_id: str, reason: str) -> None:
        with self._lock:
            acc = self._accounts.get(account_id)
            if not acc:
                return
            acc["token"] = ""
            acc["runtime"]["status"] = "needs_login"
            acc["runtime"]["last_error"] = f"Token expired: {reason}"
            acc["runtime"]["next_action_at"] = None
            self._save()
        self.log(account_id, f"Token expired ({reason}); re-login via OTP required.")

    def update_home_stats(self, account_id: str, home: dict[str, Any]) -> None:
        with self._lock:
            acc = self._accounts.get(account_id)
            if not acc or not isinstance(home, dict):
                return
            pts = (home.get("points") or {}).get("balance")
            sc = home.get("santa_catch") or {}
            if pts is not None:
                acc["stats"]["balance"] = pts
            if sc.get("plays_today") is not None:
                acc["stats"]["plays_today"] = sc.get("plays_today")
            if sc.get("my_best_score") is not None:
                acc["stats"]["best_score"] = sc.get("my_best_score")
            self._save()

    def record_play_success(self, account_id: str, score: float, points: float) -> None:
        with self._lock:
            acc = self._accounts.get(account_id)
            if not acc:
                return
            st = acc["stats"]
            st["plays_done"] += 1
            st["wins"] += 1
            st["total_score"] = round(float(st["total_score"]) + score, 2)
            st["points_earned"] = round(float(st["points_earned"]) + points, 2)
            if st.get("balance") is not None:
                st["balance"] = round(float(st["balance"]) + points, 2)
            if st.get("plays_today") is not None:
                st["plays_today"] += 1
            if st.get("best_score") is None or score > float(st["best_score"]):
                st["best_score"] = score
            st["last_score"] = score
            st["last_play_at"] = _iso_now()
            acc["runtime"]["session_runs"] = int(acc["runtime"].get("session_runs") or 0) + 1
            acc["runtime"]["session_points"] = round(float(acc["runtime"].get("session_points") or 0.0) + points, 2)
            acc["runtime"]["last_error"] = None
            self._save()

    def bump_error(self, account_id: str, message: str) -> None:
        with self._lock:
            acc = self._accounts.get(account_id)
            if not acc:
                return
            acc["stats"]["errors"] += 1
            acc["runtime"]["last_error"] = message
            self._save()
        self.log(account_id, message)

    def cleanup_worker(self, account_id: str, worker: AccountWorker) -> None:
        with self._lock:
            if self._workers.get(account_id) is worker:
                self._workers.pop(account_id, None)

    def create_account(self, data: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            phone = clean_phone(str(data.get("phone") or ""))
            label = str(data.get("label") or "").strip() or (f"Account {phone[-4:]}" if phone else f"Account {len(self._accounts) + 1}")
            acc = self._normalize_account(
                {
                    "label": label,
                    "phone": phone,
                    "token": data.get("token") or "",
                    "device_id": data.get("device_id") or str(uuid.uuid4()),
                    "mode": data.get("mode") or "balanced",
                    "proxy": data.get("proxy") or "",
                    "custom_target": data.get("custom_target"),
                    "custom_min": data.get("custom_min"),
                    "custom_max": data.get("custom_max"),
                    "cooldown_min": data.get("cooldown_min"),
                    "cooldown_max": data.get("cooldown_max"),
                    "max_rounds": data.get("max_rounds"),
                    "daily_limit": data.get("daily_limit"),
                    "target_balance": data.get("target_balance"),
                    "target_points_gain": data.get("target_points_gain"),
                    "max_duration_mins": data.get("max_duration_mins"),
                    "runs_per_hour": data.get("runs_per_hour"),
                    "points_per_hour": data.get("points_per_hour"),
                }
            )
            self._accounts[acc["id"]] = acc
            self._account_logs[acc["id"]] = deque(maxlen=200)
            self._save()
            self.log(acc["id"], f"Account created ({phone or 'no phone'})")
            return self._public_account(acc)

    def update_account(self, account_id: str, data: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            acc = self._accounts.get(account_id)
            if not acc:
                raise KeyError("Account not found")
            for field in (
                "label",
                "proxy",
                "custom_target",
                "custom_min",
                "custom_max",
                "cooldown_min",
                "cooldown_max",
                "max_rounds",
                "daily_limit",
                "target_balance",
                "target_points_gain",
                "max_duration_mins",
                "runs_per_hour",
                "points_per_hour",
            ):
                if field in data:
                    acc[field] = data[field]
            if "phone" in data and data["phone"] is not None:
                acc["phone"] = clean_phone(str(data["phone"]))
            if "mode" in data and data["mode"] in MODES:
                acc["mode"] = data["mode"]
            if "token" in data and data["token"]:
                acc["token"] = str(data["token"]).strip()
                if acc["runtime"]["status"] == "needs_login":
                    acc["runtime"]["status"] = "idle"
            self._save()
            self.log(account_id, "Account configuration updated")
            return self._public_account(acc)

    def delete_account(self, account_id: str) -> None:
        self.stop_account(account_id)
        with self._lock:
            if account_id not in self._accounts:
                raise KeyError("Account not found")
            self._accounts.pop(account_id, None)
            self._account_logs.pop(account_id, None)
            self._save()
            self.log(None, f"Deleted account {account_id}")

    def send_otp(self, account_id: str, phone: str | None = None) -> None:
        with self._lock:
            acc = self._accounts.get(account_id)
            if not acc:
                raise KeyError("Account not found")
            if phone:
                acc["phone"] = clean_phone(phone)
                self._save()
            target_phone = acc["phone"]
            client = FamePilotClient(
                device_id=acc["device_id"],
                user_agent=acc["user_agent"],
                proxy=acc.get("proxy") or None,
            )
        client.send_otp(target_phone)
        self.log(account_id, f"WhatsApp OTP sent to {target_phone}")

    def verify_otp(self, account_id: str, otp: str) -> dict[str, Any]:
        with self._lock:
            acc = self._accounts.get(account_id)
            if not acc:
                raise KeyError("Account not found")
            phone = acc["phone"]
            client = FamePilotClient(
                device_id=acc["device_id"],
                user_agent=acc["user_agent"],
                proxy=acc.get("proxy") or None,
            )
        token = client.verify_otp(phone, otp)
        with self._lock:
            acc = self._accounts[account_id]
            acc["token"] = token
            acc["runtime"]["status"] = "idle"
            acc["runtime"]["last_error"] = None
            self._save()
        self.log(account_id, "OTP verified & logged in!")
        try:
            home = client.fetch_home()
            self.update_home_stats(account_id, home)
        except ApiError:
            pass
        with self._lock:
            return self._public_account(self._accounts[account_id])

    def refresh_account(self, account_id: str) -> dict[str, Any]:
        with self._lock:
            acc = self._accounts.get(account_id)
            if not acc:
                raise KeyError("Account not found")
            if not acc.get("token"):
                raise ApiError("no_token", "Account is not logged in", 400)
            client = FamePilotClient(
                device_id=acc["device_id"],
                token=acc["token"],
                user_agent=acc["user_agent"],
                proxy=acc.get("proxy") or None,
            )
        try:
            home = client.fetch_home()
            self.update_home_stats(account_id, home)
            self.log(account_id, "Synced balance & stats from server")
        except ApiError as exc:
            if exc.status in (401, 403) or exc.code == "token_invalid":
                self.handle_token_expired(account_id, exc.message)
            raise
        with self._lock:
            return self._public_account(self._accounts[account_id])

    def start_account(self, account_id: str) -> dict[str, Any]:
        with self._lock:
            acc = self._accounts.get(account_id)
            if not acc:
                raise KeyError("Account not found")
            if not acc.get("token"):
                raise ApiError("needs_login", "Login with OTP before starting", 400)
            existing = self._workers.get(account_id)
            if existing and existing.is_alive():
                return self._public_account(acc)
            worker = AccountWorker(self, account_id)
            self._workers[account_id] = worker
            acc["runtime"]["status"] = "running"
            worker.start()
            return self._public_account(acc)

    def stop_account(self, account_id: str) -> dict[str, Any] | None:
        with self._lock:
            acc = self._accounts.get(account_id)
            worker = self._workers.get(account_id)
            if worker and worker.is_alive():
                if acc:
                    acc["runtime"]["status"] = "stopping"
                worker.stop()
            elif acc and acc["runtime"]["status"] in ("running", "cooling_down", "stopping"):
                acc["runtime"]["status"] = "idle" if acc.get("token") else "needs_login"
                acc["runtime"]["next_action_at"] = None
            return self._public_account(acc) if acc else None

    def start_all(self) -> int:
        started = 0
        with self._lock:
            ids = list(self._accounts.keys())
        for acc_id in ids:
            acc = self.get_account_raw(acc_id)
            if acc and acc.get("token"):
                try:
                    self.start_account(acc_id)
                    started += 1
                except Exception:
                    pass
        return started

    def stop_all(self) -> None:
        with self._lock:
            ids = list(self._workers.keys())
        for acc_id in ids:
            self.stop_account(acc_id)

    def shutdown(self) -> None:
        self.stop_all()
        with self._lock:
            workers = list(self._workers.values())
        for w in workers:
            w.join(timeout=3.0)

    def import_local_legacy(self) -> int:
        """Import legacy santa_simple_state.json or .natural_state.json from parent dir."""
        candidates = [
            ("Santa Simple Import", PROJECT_ROOT.parent / "santa_simple_state.json", "safe"),
            ("Natural AutoPlay Import", PROJECT_ROOT.parent / ".natural_state.json", "turbo"),
        ]
        imported = 0
        with self._lock:
            existing_phones = {a["phone"] for a in self._accounts.values() if a.get("phone")}
            existing_tokens = {a["token"] for a in self._accounts.values() if a.get("token")}

            for label, path, mode in candidates:
                if not path.exists():
                    continue
                try:
                    data = json.loads(path.read_text(encoding="utf-8"))
                except Exception:
                    continue
                token = str(data.get("token") or "").strip()
                phone = clean_phone(str(data.get("phone") or ""))
                if not token and not phone:
                    continue
                if (phone and phone in existing_phones) or (token and token in existing_tokens):
                    continue
                acc = self._normalize_account(
                    {
                        "label": f"{label} ({phone[-4:]})" if phone else label,
                        "phone": phone,
                        "device_id": data.get("device_id") or str(uuid.uuid4()),
                        "token": token,
                        "mode": mode,
                        "stats": {"plays_done": int(data.get("plays_done") or 0)},
                    }
                )
                self._accounts[acc["id"]] = acc
                self._account_logs[acc["id"]] = deque(maxlen=200)
                if phone:
                    existing_phones.add(phone)
                if token:
                    existing_tokens.add(token)
                imported += 1
                self.log(acc["id"], f"Imported from {path.name}")
            if imported:
                self._save()
        return imported

    def export_payload(self) -> dict[str, Any]:
        with self._lock:
            items = []
            for acc in self._accounts.values():
                item = copy.deepcopy(acc)
                item.pop("runtime", None)
                items.append(item)
            return {"version": 1, "exported_at": _iso_now(), "accounts": items}

    def import_payload(self, payload: dict[str, Any]) -> int:
        items = payload.get("accounts") if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            raise ValueError("Invalid backup format: expected accounts list")
        added = 0
        with self._lock:
            for item in items:
                if not isinstance(item, dict):
                    continue
                acc = self._normalize_account(item)
                self._accounts[acc["id"]] = acc
                self._account_logs.setdefault(acc["id"], deque(maxlen=200))
                added += 1
            self._save()
            self.log(None, f"Imported {added} account(s) from backup")
        return added

    def _public_runtime(self, rt: dict[str, Any]) -> dict[str, Any]:
        out = copy.deepcopy(rt)
        started_at = rt.get("started_at")
        runs = int(rt.get("session_runs") or 0)
        pts = float(rt.get("session_points") or 0.0)
        if started_at and (time.time() - float(started_at)) > 5.0 and runs > 0:
            hours = (time.time() - float(started_at)) / 3600.0
            out["runs_per_hour_actual"] = round(runs / hours, 1)
            out["points_per_hour_actual"] = round(pts / hours, 1)
        else:
            out["runs_per_hour_actual"] = 0.0
            out["points_per_hour_actual"] = 0.0
        return out

    def _public_account(self, acc: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": acc["id"],
            "label": acc["label"],
            "phone": acc["phone"],
            "device_id": acc["device_id"],
            "has_token": bool(acc.get("token")),
            "token_preview": _mask_token(acc.get("token", "")),
            "mode": acc["mode"],
            "proxy": acc.get("proxy", ""),
            "custom_target": acc.get("custom_target"),
            "custom_min": acc.get("custom_min"),
            "custom_max": acc.get("custom_max"),
            "cooldown_min": acc.get("cooldown_min"),
            "cooldown_max": acc.get("cooldown_max"),
            "max_rounds": acc.get("max_rounds"),
            "daily_limit": acc.get("daily_limit"),
            "target_balance": acc.get("target_balance"),
            "target_points_gain": acc.get("target_points_gain"),
            "max_duration_mins": acc.get("max_duration_mins"),
            "runs_per_hour": acc.get("runs_per_hour"),
            "points_per_hour": acc.get("points_per_hour"),
            "stats": copy.deepcopy(acc["stats"]),
            "runtime": self._public_runtime(acc["runtime"]),
        }

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            accounts = [self._public_account(a) for a in self._accounts.values()]
            active_count = sum(
                1 for a in accounts if a["runtime"]["status"] in ("running", "cooling_down", "stopping")
            )
            total_balance = sum(
                float(a["stats"]["balance"]) for a in accounts if a["stats"].get("balance") is not None
            )
            total_plays = sum(int(a["stats"].get("plays_done") or 0) for a in accounts)
            return {
                "accounts": accounts,
                "active_count": active_count,
                "total_accounts": len(accounts),
                "total_balance": round(total_balance, 2),
                "total_plays": total_plays,
                "modes": MODES,
                "logs": list(self._logs)[-120:],
                "server_time": time.time(),
            }

    def get_account_logs(self, account_id: str) -> list[dict[str, Any]]:
        with self._lock:
            if account_id not in self._accounts:
                raise KeyError("Account not found")
            return list(self._account_logs.get(account_id, []))
