# Santa AutoPlay — Multi-Account GUI

Unified multi-account, multi-mode Santa Catch automation dashboard combining the safe/human-like cadence of `santa_simple.py` and the physics simulator + token-timing precision of `natural_autoplay.py`.

## Modes
- **Natural / Safe**: Human-like scores (150–520, target ~320), realistic misses, 20–30s cooldowns.
- **Balanced**: Mid-high scores (450–800, target ~650), 8–15s cooldowns.
- **Turbo / Max Score**: Targets ~1000 score with 1–3s cooldowns.
- **Custom**: Per-account target score, min/max bounds, cooldowns, max rounds, and target balance stop.

## Local Run
```bash
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
```
Open `http://localhost:8000`.

## Railway Deployment
1. Push `santa-autoplay/` to a GitHub repo (or deploy via `railway up` inside `santa-autoplay/`).
2. Mount a Railway Volume at `/data` (default `DATA_DIR=/data` in `Dockerfile`) so accounts persist across redeploys.
3. Optional environment variables:
   - `ADMIN_PASSWORD`: Locks the web dashboard behind a password login.
   - `DATA_DIR`: Override state directory (default `./data` locally, `/data` in Docker).
   - `ACCOUNTS_SEED_JSON`: Optional JSON array or `{"accounts": [...]}` to seed accounts on first boot.

## Render Deployment
1. Push `santa-autoplay/` to GitHub and create a **Web Service** (or use the included `render.yaml` Blueprint).
2. Build Command: `pip install -r requirements.txt`
   Start Command: `uvicorn app.main:app --host 0.0.0.0 --port $PORT`
   Health Check Path: `/api/health`
3. Notes for Render Free Tier:
   - Free web services sleep after 15 minutes with no HTTP traffic; keep the dashboard open (it polls `/api/state` every 2s) or use an uptime pinger on `/api/health` if running 24/7.
   - Free instances have ephemeral storage; set `ACCOUNTS_SEED_JSON` or use **Export JSON / Import JSON** in the GUI (or attach a Render Disk at `/data` and set `DATA_DIR=/data` on a paid plan).
