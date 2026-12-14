# ScoreLive Mobile Gateway

Lightweight FastAPI gateway for `tunjayoff/sofascore_scraper`.

## Features
- Exposes only safe read-only mobile endpoints under `/api/mobile/v1/*`
- Keeps `SOFASCORE_SCRAPER_TOKEN` strictly on the server
- Verifies `X-Sofascore-Signature` (`HMAC-SHA256`, `t=<unix>,v1=<hex>`) at `POST /webhooks/sofascore`
- Deduplicates events by `seq` and broadcasts over WebSocket (`/ws/live`) and SSE (`/api/mobile/v1/live/stream`)
- Includes a Render Blueprint (`render.yaml`) and `Dockerfile`

## Tests
```bash
python -m pytest -v
```
