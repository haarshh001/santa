"""Santa Catch v2 deterministic simulator, H=12 lookahead solver, and multi-mode selector."""

from __future__ import annotations

import base64
import copy
import json
import math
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


# -------------------- Santa Catch v2 Deterministic Sim --------------------

def _i32(x: int) -> int:
    x &= 0xFFFFFFFF
    return x - 0x100000000 if x >= 0x80000000 else x


def _u32(x: int) -> int:
    return x & 0xFFFFFFFF


def _imul(a: int, b: int) -> int:
    return _i32(_i32(a) * _i32(b))


def _js_round(x: float) -> int:
    return math.floor(x + 0.5)


def _aT(e: float) -> float:
    return _js_round(100.0 * e) / 100.0


def _lerp(a: float, b: float, t: float) -> float:
    return a + (b - a) * t


def _default_v2_config() -> dict[str, Any]:
    return {
        "version": 0,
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
            "gold_speed_mult": 1.25,
        },
        "rank_thresholds": [20, 45, 80],
    }


def _merge_v2_config(e: dict[str, Any] | None) -> dict[str, Any]:
    aw = _default_v2_config()
    if not e:
        return aw
    out = {**aw, **e}
    out["points"] = {**aw["points"], **(e.get("points") or {})}
    out["spawn"] = {**aw["spawn"], **(e.get("spawn") or {})}
    if not (isinstance(e.get("rank_thresholds"), list) and e.get("rank_thresholds")):
        out["rank_thresholds"] = aw["rank_thresholds"]
    return out


class Sim:
    """Exact 60Hz Mulberry32 deterministic Santa Catch v2 simulator."""

    def __init__(
        self,
        seed: int,
        seconds: float = 30,
        tick_rate: int = 60,
        config: dict[str, Any] | None = None,
        demo: bool = False,
    ) -> None:
        self.tickRate = tick_rate
        self.dt = 1.0 / tick_rate
        self.total = 10**9 if demo else _js_round(seconds * tick_rate)
        self.cfg = _merge_v2_config(config)
        self.demo = demo
        self._s = _i32(seed)
        self.moves: list[list[int]] = []
        self.items: list[dict[str, Any]] = []
        self.tick = 0
        self.stacked = 0
        self.spawnT = _js_round((0.5 if demo else 1.2) * tick_rate)
        self.tally = {
            "score": 0,
            "combo": 0,
            "topStreak": 0,
            "serves": 0,
            "catches": 0,
            "scoops": 0,
            "golds": 0,
            "coalHits": 0,
            "misses": 0,
        }
        self.nextId = 0

    def rng(self) -> float:
        s = _i32(self._s + 0x6D2B79F5)
        self._s = s
        e = _imul(_i32(s ^ (_u32(s) >> 15)), _i32(1 | s))
        old = e
        e2 = _i32(old + _imul(_i32(old ^ (_u32(old) >> 7)), _i32(61 | old)))
        e3 = _i32(e2 ^ old)
        return _u32(_i32(e3 ^ (_u32(e3) >> 14))) / 4294967296.0

    @property
    def done(self) -> bool:
        return self.tick >= self.total

    def results(self) -> dict[str, Any]:
        t = self.tally
        return {
            "score": t["score"],
            "scoops": t["scoops"],
            "golds": t["golds"],
            "coal_hits": t["coalHits"],
            "serves": t["serves"],
            "top_streak": t["topStreak"],
            "misses": t["misses"],
        }

    def fallen(self, vy: float, age: int) -> int:
        return math.floor(vy * age / self.tickRate)

    def spawn_due(self, e: int, events: list[dict[str, Any]]) -> None:
        self.spawnT -= 1
        if self.spawnT > 0:
            return
        i = self.tick + 1
        n = 0.3 if self.demo else i / self.total
        r = self.rng()
        s = self.rng()
        arrs = [[self.rng() for _ in range(5)] for _ in range(3)]
        self.spawnT = _js_round(_lerp(0.85, 0.36, n) * (0.8 + 0.4 * r) * (1.5 if self.demo else 1) * self.tickRate)
        o = 3 if ((not self.demo) and i > 10 * self.tickRate and s < 0.18) else 1
        for arr in arrs[:o]:
            self.spawn(e, i, arr, events)

    def spawn(self, e: int, t: int, arr: list[float], events: list[dict[str, Any]]) -> None:
        i, n, r, s, a = arr
        l = self.cfg["spawn"]
        h = self.tickRate
        c = "scoop"
        if (not self.demo) and t > l["coal_from_s"] * h and i < l["coal_chance"]:
            c = "coal"
        elif (not self.demo) and t > l["gold_from_s"] * h and i > 1 - l["gold_chance"]:
            c = "gold"
        u = 0.27 if self.demo else t / self.total
        if n < 0.4:
            x = max(-430, min(430, e + _js_round(600 * r) - 300))
        else:
            x = _js_round(860 * r) - 430
        d = {
            "id": self.nextId,
            "type": c,
            "x": x,
            "y": 1840,
            "vy": _js_round(_lerp(540, 900, u) * (0.9 + 0.25 * s) * (l["gold_speed_mult"] if c == "gold" else 1)),
            "ph": 6 * a,
            "age": 0,
        }
        self.nextId += 1
        self.items.append(d)
        events.append({"kind": "spawn", "item": d})

    def catch_item(self, item: dict[str, Any], active: bool, events: list[dict[str, Any]]) -> None:
        n = 0
        if item["type"] == "coal":
            if active:
                tt = self.tally
                sc = _aT(tt["score"] + self.cfg["points"]["coal"])
                if self.cfg["coal_floors_at_zero"] and sc < 0:
                    sc = 0
                tt["combo"] = 0
                tt["score"] = sc
                tt["coalHits"] += 1
            self.stacked = max(0, self.stacked - 1)
        else:
            if active:
                tt = self.tally
                combo = tt["combo"] + 1
                mult = min(1 + math.floor(combo / self.cfg["combo_step"]), self.cfg["max_multiplier"])
                r = _aT(self.cfg["points"][item["type"]] * mult)
                tt["combo"] = combo
                tt["topStreak"] = max(tt["topStreak"], combo)
                tt["score"] = _aT(tt["score"] + r)
                tt["catches"] += 1
                if item["type"] == "scoop":
                    tt["scoops"] += 1
                if item["type"] == "gold":
                    tt["golds"] += 1
                n = r
            self.stacked += 1
        events.append({"kind": "catch", "item": item, "points": n})
        if self.stacked >= self.cfg["max_stack"]:
            self.stacked = 0
            if active:
                self.tally["serves"] += 1
                self.tally["score"] = _aT(self.tally["score"] + self.cfg["points"]["serve"])
            events.append({"kind": "serve"})

    def step(self, e: int) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        i = not self.done
        n = i and not self.demo
        if i:
            if (not self.demo) and (not self.moves or e != self.moves[-1][1]):
                self.moves.append([self.tick, e])
            self.spawn_due(e, events)
        for idx in range(len(self.items) - 1, -1, -1):
            r = self.items[idx]
            s = r["y"]
            r["y"] -= self.fallen(r["vy"], r["age"] + 1) - self.fallen(r["vy"], r["age"])
            r["age"] += 1
            a = 530 + 85 * self.stacked
            if s > a and r["y"] <= a and 90 > abs(r["x"] - e):
                self.items.pop(idx)
                self.catch_item(r, n, events)
            elif r["y"] < 45:
                self.items.pop(idx)
                if n and r["type"] != "coal":
                    self.tally["combo"] = 0
                    self.tally["misses"] += 1
                events.append({"kind": "miss", "item": r})
        if i:
            self.tick += 1
        return events


def _clone_sim(s: Sim) -> Sim:
    n = Sim.__new__(Sim)
    n.tickRate = s.tickRate
    n.dt = s.dt
    n.total = s.total
    n.cfg = s.cfg
    n.demo = s.demo
    n._s = s._s
    n.moves = list(s.moves)
    n.items = [dict(it) for it in s.items]
    n.tick = s.tick
    n.stacked = s.stacked
    n.spawnT = s.spawnT
    n.tally = dict(s.tally)
    n.nextId = s.nextId
    return n


def _cross_eta(s: Sim, it: dict[str, Any]) -> int | None:
    a = 530 + 85 * s.stacked
    if it["y"] <= a:
        return None
    y = it["y"]
    age = it["age"]
    vy = it["vy"]
    base = s.fallen(vy, age)
    k = 1
    while True:
        ny = y - (s.fallen(vy, age + k) - base)
        if ny <= a:
            return k
        k += 1
        if k > 400:
            return None


def _greedy_step(s: Sim, spd: int) -> int:
    e = s.moves[-1][1] if s.moves else 0
    a = 530 + 85 * s.stacked
    crossing = []
    for it in s.items:
        ny = it["y"] - (s.fallen(it["vy"], it["age"] + 1) - s.fallen(it["vy"], it["age"]))
        if it["y"] > a and ny <= a:
            crossing.append(it)
    target = None
    if crossing:
        non_coal = [it for it in crossing if it["type"] != "coal"]
        coals = [it for it in crossing if it["type"] == "coal"]
        if non_coal:
            non_coal.sort(key=lambda it: 0 if it["type"] == "gold" else 1)
            tx = non_coal[0]["x"]
            cand = None
            for off in (0, 20, -20, 40, -40, 60, -60, 80, -80):
                ex = max(-430, min(430, tx + off))
                if abs(ex - tx) < 90 and all(abs(ex - c["x"]) >= 90 for c in coals):
                    cand = ex
                    break
            target = tx if cand is None else cand
        elif coals:
            c = coals[0]
            target = max(-430, min(430, c["x"] + (95 if c["x"] <= 0 else -95)))
            if abs(target - c["x"]) < 90:
                target = max(-430, min(430, c["x"] + 95))
    if target is None:
        best = None
        for it in s.items:
            if it["type"] == "coal":
                continue
            eta = _cross_eta(s, it)
            if eta is not None and (best is None or eta < best[0]):
                best = (eta, it)
        target = best[1]["x"] if best is not None else 0
    d = target - e
    if d > spd:
        return e + spd
    if d < -spd:
        return e - spd
    return max(-430, min(430, e + d))


def _eval_cand(s: Sim, e: int, spd: int, H: int) -> float:
    c = _clone_sim(s)
    c.step(e)
    for _ in range(H):
        if c.done:
            break
        c.step(_greedy_step(c, spd))
    t = c.tally
    return t["score"] + 0.25 * t["combo"] - 3.0 * t["misses"]


def _choose_e(s: Sim, spd: int, H: int = 12) -> int:
    e = s.moves[-1][1] if s.moves else 0
    cands = {e, max(-430, e - spd), min(430, e + spd), max(-430, e - spd // 2), min(430, e + spd // 2)}
    for it in s.items:
        tx = max(-430, min(430, it["x"]))
        if abs(tx - e) <= spd:
            cands.add(tx)
        cands.add(max(-430, min(430, e + (spd if tx > e else -spd))))
    best_e, best_v = e, -1e18
    for cand in cands:
        v = _eval_cand(s, cand, spd, H)
        if v > best_v:
            best_v, best_e = v, cand
    return best_e


def play_v2_sim(
    seed: int,
    seconds: float = 30,
    tick_rate: int = 60,
    config: dict[str, Any] | None = None,
    mode: str = "balanced",
    custom_target: float | None = None,
    custom_min: float | None = None,
    custom_max: float | None = None,
) -> Sim:
    """Run deterministic Santa Catch v2 simulation, pacing/capping score according to mode."""
    preset = MODES.get(mode, MODES["balanced"])
    min_score = float(custom_min if custom_min is not None else preset["min_score"])
    max_score = float(custom_max if custom_max is not None else preset["max_score"])
    if max_score < min_score:
        max_score = min_score

    raw_target = custom_target if custom_target is not None else preset.get("target_score")
    if mode == "turbo" and custom_target is None and custom_max is None:
        stop_score: float | None = None  # full H=12 max score
    elif raw_target is not None:
        stop_score = max(min_score, min(max_score, float(raw_target) * random.uniform(0.90, 1.10)))
    else:
        stop_score = random.uniform(min_score, max_score)

    spd = 24
    H = 12
    s = Sim(seed, seconds=seconds, tick_rate=tick_rate, config=config)
    parked_x: int | None = None
    while not s.done:
        if stop_score is not None and s.tally["score"] >= stop_score:
            if parked_x is None:
                parked_x = s.moves[-1][1] if s.moves else 0
            s.step(parked_x)
        else:
            s.step(_choose_e(s, spd, H))
    return s


# -------------------- Legacy helper (kept for compatibility) --------------------

def pick_round_for_mode(
    cfg: dict[str, Any],
    seconds: int,
    mode: str = "balanced",
    custom_target: float | None = None,
    custom_min: float | None = None,
    custom_max: float | None = None,
) -> dict[str, Any]:
    """Run a seeded Santa Catch v2 simulation and return its results dict."""
    sim = play_v2_sim(
        seed=random.randrange(1 << 30),
        seconds=seconds,
        tick_rate=60,
        config=cfg,
        mode=mode,
        custom_target=custom_target,
        custom_min=custom_min,
        custom_max=custom_max,
    )
    return sim.results()
