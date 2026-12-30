"""Configuration, constants, and game mode presets for Santa AutoPlay."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

API_BASE = "https://api.famepilot.com/loyalty/public/"
SITE_BASE = "https://rewards.naturalicecreams.in"
LOYALTY_DOMAIN = "rewards.naturalicecreams.in"
REQUEST_TIMEOUT = 20

ACTION_START = "00fedc5343ae67308eccb67274cdb3581025906338"
ACTION_PLAY = "40c446939f8f8f7f1b839e861e9d4af703a1af6bb9"
ROUTER_TREE = (
    "%5B%22%22%2C%7B%22children%22%3A%5B%22(app)%22%2C%7B%22children%22%3A%5B%22play%22%2C"
    "%7B%22children%22%3A%5B%22game%22%2C%7B%22children%22%3A%5B%22__PAGE__%22%2C%7B%7D%2Cnull%2Cnull%2C162%5D%7D"
    "%2Cnull%2Cnull%2C98%5D%7D%2Cnull%2Cnull%2C98%5D%7D%2Cnull%2Cnull%2C66%5D%7D%2Cnull%2Cnull%2C18%5D"
)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("DATA_DIR", str(PROJECT_ROOT / "data")))
STATE_FILE = DATA_DIR / "accounts.json"

ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "").strip()
PORT = int(os.environ.get("PORT", "8000"))
HOST = os.environ.get("HOST", "0.0.0.0")

USER_AGENTS = [
    "Mozilla/5.0 (Linux; Android 15; SM-S938B) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (Linux; Android 14; Pixel 9 Pro) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/134.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (Linux; Android 15; OnePlus 13) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Mobile Safari/537.36",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_2 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.2 Mobile/15E148 Safari/604.1",
]

DEFAULT_GAME_CFG: dict[str, Any] = {
    "points": {"scoop": 1, "gold": 2, "coal": -1.5, "serve": 10},
    "combo_step": 4,
    "max_multiplier": 5,
    "max_stack": 4,
    "coal_floors_at_zero": True,
    "spawn": {
        "coal_chance": 0.15,
        "coal_from_s": 3,
        "gold_chance": 0.1,
        "gold_from_s": 5,
    },
}

MODES: dict[str, dict[str, Any]] = {
    "safe": {
        "id": "safe",
        "name": "Natural / Safe",
        "description": "Random human-like scores (100–300) every round, realistic misses & 20–30s cooldowns.",
        "target_score": None,
        "min_score": 100,
        "max_score": 300,
        "max_streak": 65,
        "catch_probs": [0.74, 0.78, 0.82, 0.86, 0.90],
        "coal_probs": [0.08, 0.15, 0.22, 0.30],
        "cooldown_min": 20.0,
        "cooldown_max": 30.0,
        "tries": 500,
    },
    "balanced": {
        "id": "balanced",
        "name": "Balanced",
        "description": "Random mid-range scores (280–680) every round with 8–15s cooldowns.",
        "target_score": None,
        "min_score": 280,
        "max_score": 680,
        "max_streak": 120,
        "catch_probs": [0.84, 0.88, 0.92, 0.95],
        "coal_probs": [0.0, 0.08, 0.15],
        "cooldown_min": 8.0,
        "cooldown_max": 15.0,
        "tries": 800,
    },
    "turbo": {
        "id": "turbo",
        "name": "Turbo / Max Score",
        "description": "High-score optimizer (750–1150) with minimal 1–3s cooldown.",
        "target_score": None,
        "min_score": 750,
        "max_score": 1150,
        "max_streak": 999,
        "catch_probs": [0.88, 0.92, 0.95, 0.98, 1.0],
        "coal_probs": [None, None, 0.0, 0.2],
        "cooldown_min": 1.0,
        "cooldown_max": 3.0,
        "tries": 1200,
    },
    "custom": {
        "id": "custom",
        "name": "Custom",
        "description": "Custom random score range (Min–Max) or fixed target, plus custom cooldowns.",
        "target_score": None,
        "min_score": 100,
        "max_score": 300,
        "max_streak": 999,
        "catch_probs": [0.78, 0.84, 0.90, 0.95, 1.0],
        "coal_probs": [None, 0.0, 0.12, 0.2],
        "cooldown_min": 5.0,
        "cooldown_max": 12.0,
        "tries": 1000,
    },
}
