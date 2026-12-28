"""Santa Catch physics simulator, token timing decoder, and multi-mode selector."""

from __future__ import annotations

import base64
import copy
import json
import random
from typing import Any

from .config import DEFAULT_GAME_CFG, MODES


def merge_game_cfg(remote: dict[str, Any] | None) -> dict[str, Any]:
    """Merge server-supplied game config with local defaults."""
    cfg = copy.deepcopy(DEFAULT_GAME_CFG)
    if isinstance(remote, dict):
        for k, v in remote.items():
            if k in ("points", "spawn") and isinstance(v, dict):
                cfg[k].update(v)
            elif v is not None:
                cfg[k] = v
    return cfg


def decode_session_timing(token: str) -> tuple[float | None, int | None]:
    """Decode start timestamp (t) and duration (s) from FamePilot session token."""
    try:
        first = token.split(":")[0]
        pad = "=" * (-len(first) % 4)
        obj = json.loads(base64.urlsafe_b64decode(first + pad).decode("utf-8"))
        t_val = obj.get("t")
        s_val = obj.get("s")
        return (float(t_val) if t_val is not None else None, int(s_val or 30))
    except Exception:
        return None, None


def simulate_round(
    cfg: dict[str, Any],
    seconds: int = 30,
    catch_prob: float = 0.92,
    seed: int | None = None,
    coal_prob: float | None = None,
) -> dict[str, Any]:
    """Simulate a single Santa Catch round matching the game's spawn & scoring rules."""
    rnd = random.Random(seed)
    pts = cfg["points"]
    step = max(1, int(cfg.get("combo_step", 4)))
    max_mult = int(cfg.get("max_multiplier", 5))
    max_stack = int(cfg.get("max_stack", 4))
    sp = cfg.get("spawn", {})
    coal_chance = float(sp.get("coal_chance", 0.15))
    coal_from = float(sp.get("coal_from_s", 3))
    gold_chance = float(sp.get("gold_chance", 0.1))
    gold_from = float(sp.get("gold_from_s", 5))

    def r2(x: float) -> float:
        return round(x * 100) / 100

    t = 0.0
    spawn_t = 0.6
    combo = 0
    score = 0.0
    top = 0
    scoops = golds = coals = serves = misses = 0
    stack = 0

    while True:
        t += spawn_t
        if t >= seconds:
            break
        e = t / max(1, seconds)
        spawn_t = (0.85 + (0.36 - 0.85) * e) * (0.8 + rnd.random() * 0.4)

        n = 2 if (t > 10 and rnd.random() < 0.18) else 1
        for _ in range(n):
            r = rnd.random()
            if t > coal_from and r < coal_chance:
                typ = "coal"
            elif t > gold_from and r > 1 - gold_chance:
                typ = "gold"
            else:
                typ = "scoop"

            if typ == "coal":
                effective_coal_p = catch_prob if coal_prob is None else coal_prob
                if rnd.random() < effective_coal_p:
                    score = r2(score + pts["coal"])
                    if cfg.get("coal_floors_at_zero", True) and score < 0:
                        score = 0.0
                    combo = 0
                    coals += 1
                    if stack > 0:
                        stack -= 1
                continue

            if rnd.random() >= catch_prob:
                misses += 1
                combo = 0
                continue

            combo += 1
            mult = min(1 + combo // step, max_mult)
            score = r2(score + pts[typ] * mult)
            top = max(top, combo)
            if typ == "scoop":
                scoops += 1
            else:
                golds += 1
            stack += 1
            if stack >= max_stack:
                serves += 1
                score = r2(score + pts["serve"])
                stack = 0

    return {
        "score": score,
        "scoops": int(scoops),
        "golds": int(golds),
        "coal_hits": int(coals),
        "serves": int(serves),
        "top_streak": int(top),
        "misses": int(misses),
    }


def pick_round_for_mode(
    cfg: dict[str, Any],
    seconds: int,
    mode: str = "balanced",
    custom_target: float | None = None,
    custom_min: float | None = None,
    custom_max: float | None = None,
) -> dict[str, Any]:
    """Select a simulated round tailored to the mode, randomizing within [min, max] when no fixed target is set."""
    preset = MODES.get(mode, MODES["balanced"])
    min_score = float(custom_min if custom_min is not None else preset["min_score"])
    max_score = float(custom_max if custom_max is not None else preset["max_score"])
    if max_score < min_score:
        max_score = min_score

    raw_target = custom_target if custom_target is not None else preset.get("target_score")
    if raw_target is not None:
        # Add slight natural variance (+/- 10%) around an explicit target, clamped to bounds
        base_t = float(raw_target)
        target = max(min_score, min(max_score, base_t * random.uniform(0.90, 1.10)))
    else:
        target = random.uniform(min_score, max_score)

    max_streak = int(preset.get("max_streak", 999))
    catch_probs = preset["catch_probs"]
    coal_probs = preset["coal_probs"]
    tries = int(preset.get("tries", 800))

    best: dict[str, Any] | None = None
    best_diff: float | None = None
    fallback: dict[str, Any] | None = None
    fallback_diff: float | None = None

    for _ in range(tries):
        p = random.choice(catch_probs)
        coal_p = random.choice(coal_probs)
        sim = simulate_round(
            cfg,
            seconds=seconds,
            catch_prob=p,
            seed=random.randrange(1 << 30),
            coal_prob=coal_p,
        )
        diff = abs(sim["score"] - target)
        if fallback is None or diff < fallback_diff:
            fallback, fallback_diff = sim, diff

        if sim["score"] < min_score or sim["score"] > max_score:
            continue
        if sim["top_streak"] > max_streak:
            continue

        if best is None or diff < best_diff:
            best, best_diff = sim, diff

        if diff <= max(2.0, target * 0.03):
            break

    if best is not None:
        return best
    if fallback is not None:
        return fallback
    return simulate_round(cfg, seconds=seconds, catch_prob=0.92, coal_prob=0.0)
