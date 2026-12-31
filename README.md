# Qubo Cloud-to-Local Stream Proxy (Docker)

Turns Qubo's **single-consumer, short-lived cloud Wowza RTSPS streams** into **always-available local RTSP, WebRTC, HLS, MP4, and JPEG snapshot streams** that any device on your LAN (Home Assistant, Frigate, VLC, NVR, phones, browsers) can watch simultaneously.

**Docker Hub Image (multi-arch `linux/amd64` + `linux/arm64`):** `vijaykirann/qubo-cloud2local-rtsp:latest`

## How It Works

```text
Qubo Cloud (Wowza RTSPS, TCP 443, ~2–5 min token)
        │  (single session, auto-renewed on-demand)
        ▼
qubo_bridge.py pipe  ──▶  ffmpeg (-rtsp_transport tcp -c copy -f mpegts)
        │
        ▼
go2rtc  ──┬─▶ rtsp://<host>:8554/<camera_slug>               (VLC, Frigate, HA, NVR)
          ├─▶ http://<host>:1984/stream.html?src=<slug>      (Browser WebRTC / MSE)
          ├─▶ http://<host>:1984/api/stream.mp4?src=<slug>   (HTTP MP4)
          └─▶ http://<host>:1984/api/frame.jpeg?src=<slug>   (Snapshot)
```

- **Zero transcoding** (`-c copy`): tiny CPU footprint even on low-power hosts.
- **On-demand**: when nobody is watching, the cloud stream is torn down automatically (`DELETE /stream-manager/api/v2/...`).
- **Multiple viewers**: all local clients share the single cloud session.
- **Session persistence**: `source_device_id` and JWT tokens are saved in `./data/session.json` so container restarts don't trigger `ERR_SM_050: Login Limit reached`.

## Deploy Using Prebuilt Image (e.g. `/srv/qubo-stream`)

You only need `docker-compose.yml` on the server — no source clone or build required:

```bash
mkdir -p /srv/qubo-stream && cd /srv/qubo-stream
curl -fsSLO https://raw.githubusercontent.com/vijaykirann/qubo-cloud2local-rtsp/main/docker-compose.yml
# Edit QUBO_EMAIL and QUBO_PASSWORD directly in docker-compose.yml
docker compose pull && docker compose up -d
docker compose logs -f
```

Update to the latest published image anytime:
```bash
cd /srv/qubo-stream
docker compose pull && docker compose up -d
```

The logs print every discovered camera slug and its local RTSP URL, for example:
```text
[driveway_cam] Driveway Cam (HCO06) -> rtsp://<host>:8554/driveway_cam
```

Open `http://<host>:1984` in a browser to preview live feeds immediately!

## Publishing to Docker Hub

### Option A: Automated via GitHub Actions (multi-arch)
Add two repository secrets in **GitHub → Settings → Secrets and variables → Actions**:
- `DOCKERHUB_USERNAME`: `vijaykirann`
- `DOCKERHUB_TOKEN`: a Docker Hub Personal Access Token (Read & Write)

Every push to `main` or `v*` tag automatically builds and pushes `linux/amd64` + `linux/arm64` to `vijaykirann/qubo-cloud2local-rtsp` (see [docker-publish.yml](.github/workflows/docker-publish.yml)).

### Option B: Manual local build & push
```bash
docker login
./build-and-push.sh          # pushes vijaykirann/qubo-cloud2local-rtsp:latest
./build-and-push.sh v0.1.0   # pushes :v0.1.0 and :latest
```

## Using in Home Assistant / Frigate / VLC

- **Home Assistant (Generic Camera / WebRTC Camera):** `rtsp://<host>:8554/<camera_slug>`
- **VLC:** `vlc rtsp://<host>:8554/<camera_slug>`
- **Frigate:**
  ```yaml
  cameras:
    driveway_cam:
      ffmpeg:
        inputs:
          - path: rtsp://<host>:8554/driveway_cam
            roles: [detect, record]
  ```

> **Audio note:** If a browser/WebRTC player has no sound because the camera sends non-Opus audio (e.g. PCMA/G.711), you can point a second `go2rtc` stream at `ffmpeg:<slug>#video=copy#audio=opus`.

## Security Notes

- Only expose ports `1984`, `8554`, and `8555` on your **trusted LAN / VPN** (not directly to the internet).
- Never commit your real `QUBO_EMAIL` / `QUBO_PASSWORD` or `./data/session.json`.
