#!/usr/bin/env python3
"""Qubo Cloud RTSPS -> Local RTSP / WebRTC / HLS bridge powered by go2rtc + ffmpeg.

Modes:
  serve   Discover cameras, persist session tokens, write go2rtc.yaml, run go2rtc.
  pipe    Invoked on-demand by go2rtc exec: to stream a single camera continuously
          to stdout as MPEG-TS, transparently re-minting expiring Wowza RTSPS URLs.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import uuid
from typing import Any

import aiohttp

from qubo_pkg.api import (
    QuboApiError,
    QuboAuthError,
    QuboCloudClient,
    QuboDevice,
    QuboTokens,
    build_debug_stream_url,
)
from qubo_pkg.const import DEFAULT_BASE_URL

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
_LOGGER = logging.getLogger("qubo_bridge")

DATA_DIR = Path(os.getenv("QUBO_DATA_DIR", "/data"))
SESSION_FILE = DATA_DIR / "session.json"
DEVICES_FILE = DATA_DIR / "devices.json"
GO2RTC_CONFIG_FILE = DATA_DIR / "go2rtc.yaml"


def slugify(name: str, fallback: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", name.strip().lower()).strip("_")
    return slug or fallback[:8].lower()


def _load_json(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning("Could not read %s: %s", path, err)
        return {}


def _save_json_private(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=2)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    tmp.replace(path)


async def _get_authenticated_client(session: aiohttp.ClientSession) -> QuboCloudClient:
    """Reuse saved session/device ID to avoid burning Qubo login slots (ERR_SM_050)."""
    saved = _load_json(SESSION_FILE)
    source_device_id = saved.get("source_device_id") or str(uuid.uuid4())
    user_app_id = saved.get("user_app_id") or source_device_id
    base_url = os.getenv("QUBO_BASE_URL", DEFAULT_BASE_URL).strip() or DEFAULT_BASE_URL

    tokens: QuboTokens | None = None
    if saved.get("access_token"):
        tokens = QuboTokens(
            access_token=saved["access_token"],
            refresh_token=saved.get("refresh_token"),
            user_uuid=saved.get("user_uuid"),
            expires_at=saved.get("expires_at"),
        )

    client = QuboCloudClient(
        session,
        base_url=base_url,
        source_device_id=source_device_id,
        user_app_id=user_app_id,
        tokens=tokens,
    )

    def _persist() -> None:
        if not client.tokens:
            return
        _save_json_private(
            SESSION_FILE,
            {
                "source_device_id": client.source_device_id,
                "user_app_id": client.user_app_id,
                "access_token": client.tokens.access_token,
                "refresh_token": client.tokens.refresh_token,
                "user_uuid": client.tokens.user_uuid,
                "expires_at": client.tokens.expires_at,
            },
        )

    if client.tokens is not None:
        if client.tokens.is_expiring() and client.tokens.refresh_token:
            try:
                _LOGGER.info("Refreshing cached Qubo access token")
                await client.refresh_access_token()
                _persist()
            except QuboAuthError as err:
                _LOGGER.warning("Token refresh failed (%s); logging in again", err)
                client.tokens = None
        else:
            _persist()
            return client

    email = os.getenv("QUBO_EMAIL", "").strip()
    password = os.getenv("QUBO_PASSWORD", "")
    if not email or not password:
        raise RuntimeError(
            "No valid cached session in /data/session.json and QUBO_EMAIL/QUBO_PASSWORD not set"
        )

    _LOGGER.info("Logging into Qubo cloud as %s", email)
    await client.login_with_email(email, password)
    _persist()
    return client


def _filter_devices(devices: list[QuboDevice]) -> list[tuple[str, QuboDevice]]:
    raw_filter = os.getenv("QUBO_CAMERAS", "").strip()
    wanted = {x.strip().lower() for x in raw_filter.split(",") if x.strip()}
    used_slugs: set[str] = set()
    selected: list[tuple[str, QuboDevice]] = []
    for dev in devices:
        base = slugify(dev.name, dev.device_uuid)
        slug = base
        idx = 2
        while slug in used_slugs:
            slug = f"{base}_{idx}"
            idx += 1
        used_slugs.add(slug)
        if wanted and slug.lower() not in wanted and dev.device_uuid.lower() not in wanted:
            continue
        selected.append((slug, dev))
    return selected


def _build_go2rtc_yaml(cameras: list[tuple[str, QuboDevice]]) -> str:
    api_port = int(os.getenv("GO2RTC_API_PORT", "1984"))
    rtsp_port = int(os.getenv("GO2RTC_RTSP_PORT", "8554"))
    quality = os.getenv("QUBO_QUALITY", "high").strip().lower() or "high"

    lines = [
        "api:",
        f'  listen: ":{api_port}"',
        "rtsp:",
        f'  listen: ":{rtsp_port}"',
        "webrtc:",
        '  listen: ":8555"',
        "streams:",
    ]
    for slug, dev in cameras:
        cmd = (
            f"exec:python3 /app/qubo_bridge.py pipe "
            f"--device-uuid {dev.device_uuid} --quality {quality}"
        )
        lines.append(f"  {slug}:")
        lines.append(f'    - "{cmd}"')
    return "\n".join(lines) + "\n"


def _persist_devices_cache(cameras: list[tuple[str, QuboDevice]]) -> None:
    payload = {
        slug: {
            "device_uuid": dev.device_uuid,
            "unit_uuid": dev.unit_uuid,
            "entity_uuid": dev.entity_uuid,
            "name": dev.name,
            "model_code": dev.model_code,
            "device_type": dev.capabilities.device_type,
        }
        for slug, dev in cameras
    }
    _save_json_private(DEVICES_FILE, payload)


async def cmd_serve() -> int:
    async with aiohttp.ClientSession() as session:
        client = await _get_authenticated_client(session)
        devices = await client.discover_cameras()
        if not devices:
            _LOGGER.error("No Qubo cameras discovered on this account")
            return 1

        cameras = _filter_devices(devices)
        if not cameras:
            _LOGGER.error("QUBO_CAMERAS filter matched 0 cameras")
            return 1

        _persist_devices_cache(cameras)
        yaml_text = _build_go2rtc_yaml(cameras)
        GO2RTC_CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        GO2RTC_CONFIG_FILE.write_text(yaml_text, encoding="utf-8")

        _LOGGER.info("Configured %d camera stream(s) in %s:", len(cameras), GO2RTC_CONFIG_FILE)
        for slug, dev in cameras:
            _LOGGER.info(
                "  [%s] %s (%s) -> rtsp://<host>:%s/%s",
                slug,
                dev.name,
                dev.model_code,
                os.getenv("GO2RTC_RTSP_PORT", "8554"),
                slug,
            )

    # Hand off foreground to go2rtc so Docker signals propagate directly
    os.execvp("go2rtc", ["go2rtc", "-config", str(GO2RTC_CONFIG_FILE)])
    return 0


def _load_cached_device(device_uuid: str) -> QuboDevice:
    cache = _load_json(DEVICES_FILE)
    for info in cache.values():
        if isinstance(info, dict) and info.get("device_uuid") == device_uuid:
            from qubo_pkg.models import get_capabilities

            caps = get_capabilities(info.get("model_code"))
            return QuboDevice(
                device_uuid=info["device_uuid"],
                unit_uuid=info["unit_uuid"],
                entity_uuid=info.get("entity_uuid", ""),
                name=info.get("name", device_uuid),
                model_code=info.get("model_code", ""),
                capabilities=caps,
            )
    raise RuntimeError(f"Device UUID {device_uuid} not found in {DEVICES_FILE}")


async def cmd_pipe(device_uuid: str, quality: str) -> int:
    """Continuously pipe Wowza RTSPS -> MPEG-TS stdout, auto-renewing tokens."""
    stop_event = asyncio.Event()
    active_proc: asyncio.subprocess.Process | None = None

    def _request_stop() -> None:
        stop_event.set()
        if active_proc and active_proc.returncode is None:
            active_proc.terminate()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, _request_stop)
        except NotImplementedError:
            pass

    dev = _load_cached_device(device_uuid)
    stream_type_override = os.getenv("QUBO_STREAM_TYPE_OVERRIDE", "").strip() or None
    reconnect_delay = float(os.getenv("RECONNECT_DELAY_SECONDS", "1"))
    max_backoff = float(os.getenv("MAX_BACKOFF_SECONDS", "30"))
    extra_args = os.getenv("QUBO_FFMPEG_EXTRA", "").split()
    backoff = reconnect_delay

    async with aiohttp.ClientSession() as session:
        client = await _get_authenticated_client(session)
        while not stop_event.is_set():
            stream_session = None
            try:
                stream_session = await client.start_stream(
                    dev,
                    quality=quality,
                    stream_type_override=stream_type_override,
                )
                # Persist rotated tokens if refresh happened during start_stream
                if client.tokens:
                    _save_json_private(
                        SESSION_FILE,
                        {
                            "source_device_id": client.source_device_id,
                            "user_app_id": client.user_app_id,
                            "access_token": client.tokens.access_token,
                            "refresh_token": client.tokens.refresh_token,
                            "user_uuid": client.tokens.user_uuid,
                            "expires_at": client.tokens.expires_at,
                        },
                    )
                _LOGGER.info(
                    "Streaming %s (%s): %s",
                    dev.name,
                    quality,
                    build_debug_stream_url(stream_session.url),
                )
                cmd = [
                    "ffmpeg",
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-fflags",
                    "+genpts+discardcorrupt",
                    "-rtsp_transport",
                    "tcp",
                    "-i",
                    stream_session.url,
                    "-c:v",
                    "copy",
                    "-c:a",
                    "copy",
                    *extra_args,
                    "-f",
                    "mpegts",
                    "pipe:1",
                ]
                active_proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=sys.stdout.buffer,
                    stderr=subprocess.PIPE,
                )
                _, stderr_data = await active_proc.communicate()
                if stderr_data:
                    _LOGGER.debug(
                        "ffmpeg stderr (%s): %s",
                        dev.name,
                        stderr_data.decode("utf-8", errors="replace").strip()[:300],
                    )
                backoff = reconnect_delay
            except BrokenPipeError:
                _LOGGER.info("Downstream consumer disconnected for %s", dev.name)
                break
            except (QuboApiError, QuboAuthError) as err:
                _LOGGER.warning("Stream mint/relay error for %s: %s", dev.name, err)
                backoff = min(max_backoff, max(reconnect_delay, backoff * 2))
            finally:
                active_proc = None
                if stream_session is not None:
                    await client.stop_stream(dev, stream_session)

            if stop_event.is_set():
                break
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=backoff)
            except asyncio.TimeoutError:
                pass

    return 0


def main(argv: list[str]) -> int:
    if len(argv) >= 2 and argv[1] == "serve":
        return asyncio.run(cmd_serve())
    if len(argv) >= 2 and argv[1] == "pipe":
        device_uuid = ""
        quality = os.getenv("QUBO_QUALITY", "high")
        i = 2
        while i < len(argv):
            if argv[i] == "--device-uuid" and i + 1 < len(argv):
                device_uuid = argv[i + 1]
                i += 2
            elif argv[i] == "--quality" and i + 1 < len(argv):
                quality = argv[i + 1]
                i += 2
            else:
                i += 1
        if not device_uuid:
            _LOGGER.error("Missing --device-uuid")
            return 2
        return asyncio.run(cmd_pipe(device_uuid, quality))
    _LOGGER.error("Usage: qubo_bridge.py <serve|pipe --device-uuid UUID [--quality high|low]>")
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
