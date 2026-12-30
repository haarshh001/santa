"""Tests for simulator, modes, account manager, and FastAPI endpoints."""

from __future__ import annotations

import base64
import json
import random
import tempfile
from pathlib import Path

from fastapi.testclient import TestClient

from app.client import FamePilotClient, clean_phone
from app.config import DEFAULT_GAME_CFG
from app.main import app, manager
from app.manager import AccountManager, compute_next_hour_wait
from app.simulator import Sim, decode_session_timing, merge_game_cfg, pick_round_for_mode, play_v2_sim


def test_clean_phone():
    assert clean_phone("+91 98765-43210") == "9876543210"
    assert clean_phone("919876543210") == "9876543210"
    assert clean_phone("9876543210") == "9876543210"


def test_compute_next_hour_wait():
    wait_sec, resume_str = compute_next_hour_wait(random.Random(1), min_jitter=20.0, max_jitter=180.0)
    assert 20.0 <= wait_sec <= 3780.0
    assert len(resume_str.split(":")) == 3
    assert not resume_str.endswith(":00:00")


def test_decode_session_timing():
    payload = base64.urlsafe_b64encode(json.dumps({"t": 1700000000.5, "s": 30}).encode()).decode().rstrip("=")
    t_val, s_val = decode_session_timing(f"{payload}:sig")
    assert t_val == 1700000000.5
    assert s_val == 30
    assert decode_session_timing("invalid") == (None, None)


def test_merge_game_cfg():
    merged = merge_game_cfg({"points": {"gold": 5}, "max_stack": 6})
    assert merged["points"]["gold"] == 5
    assert merged["points"]["scoop"] == DEFAULT_GAME_CFG["points"]["scoop"]
    assert merged["max_stack"] == 6


def test_simulate_and_modes():
    cfg = merge_game_cfg(None)
    s_safe_scores = [pick_round_for_mode(cfg, 30, mode="safe")["score"] for _ in range(4)]
    assert all(sc >= 100 for sc in s_safe_scores)

    s_turbo = play_v2_sim(seed=12345, seconds=30, tick_rate=60, config=cfg, mode="turbo")
    assert s_turbo.results()["score"] > 100
    assert len(s_turbo.moves) > 0

    # Deterministic replay check for same seed & moves
    s1 = Sim(seed=999, seconds=10, tick_rate=60, config=cfg)
    s2 = Sim(seed=999, seconds=10, tick_rate=60, config=cfg)
    while not s1.done:
        s1.step(0)
        s2.step(0)
    assert s1.results() == s2.results()


def test_parse_rsc_data():
    rsc = '0:["$@1",["test",null]]\n1:{"ok":true,"data":{"seed":42,"seconds":30}}\n'
    parsed = FamePilotClient._parse_rsc_data(rsc)
    assert parsed == {"ok": True, "data": {"seed": 42, "seconds": 30}}


def test_account_manager_crud_and_backup():
    with tempfile.TemporaryDirectory() as tmp:
        mgr = AccountManager(state_file=Path(tmp) / "accounts.json")
        acc = mgr.create_account({"label": "Test 1", "phone": "+91 9876543210", "mode": "safe", "token": "tok_1234567890"})
        assert acc["phone"] == "9876543210"
        assert acc["mode"] == "safe"
        assert acc["has_token"] is True
        assert acc["runtime"]["status"] == "idle"

        updated = mgr.update_account(acc["id"], {"mode": "turbo", "max_rounds": 5})
        assert updated["mode"] == "turbo"
        assert updated["max_rounds"] == 5

        exported = mgr.export_payload()
        assert len(exported["accounts"]) == 1

        mgr.delete_account(acc["id"])
        assert mgr.get_state()["total_accounts"] == 0

        imported = mgr.import_payload(exported)
        assert imported == 1
        assert mgr.get_state()["total_accounts"] == 1


def test_fastapi_endpoints():
    with tempfile.TemporaryDirectory() as tmp:
        manager.state_file = Path(tmp) / "api_accounts.json"
        manager._accounts.clear()
        manager._account_logs.clear()

        client = TestClient(app)
        r = client.get("/api/health")
        assert r.status_code == 200
        assert r.json()["ok"] is True

        r = client.get("/")
        assert r.status_code == 200
        assert "Santa AutoPlay" in r.text

        r = client.post("/api/accounts", json={"label": "WebAcc", "phone": "9988776655", "mode": "balanced"})
        assert r.status_code == 200
        acc_id = r.json()["account"]["id"]

        r = client.get("/api/state")
        assert r.status_code == 200
        assert r.json()["total_accounts"] == 1

        r = client.patch(
            f"/api/accounts/{acc_id}",
            json={
                "mode": "turbo",
                "max_rounds": 25,
                "runs_per_hour": 30,
                "points_per_hour": 300,
                "daily_limit": 120,
                "target_points_gain": 500,
                "max_duration_mins": 60,
            },
        )
        assert r.status_code == 200
        acc_data = r.json()["account"]
        assert acc_data["mode"] == "turbo"
        assert acc_data["max_rounds"] == 25
        assert acc_data["runs_per_hour"] == 30
        assert acc_data["points_per_hour"] == 300
        assert acc_data["daily_limit"] == 120
        assert acc_data["target_points_gain"] == 500
        assert acc_data["max_duration_mins"] == 60

        r = client.delete(f"/api/accounts/{acc_id}")
        assert r.status_code == 200
