import requests
import socket
import time
import os
import json
import logging
import signal
import threading
from datetime import datetime, timezone
from urllib.parse import urlparse, urlunparse
from pathlib import Path

from config import (
    SENSOR_DEVICE_ID,
    SENSOR_INTERVAL,
    CAMERA_INTERVAL,
    IOT_API_KEY,
    ENABLE_CLOUDINARY_UPLOAD,
    ENABLE_WEBSOCKET_SEND,
    WS_SEND_METADATA_FIRST,
    WS_PING_INTERVAL,
    WS_PING_TIMEOUT,
    WS_MAX_CONNECTION_AGE_S,
    CAMERA_SEND_PRECAPTURE_STATUS_IMAGE,
    USE_TEST_IMAGES,
    TEST_IMAGES_DIR,
    USE_TRAINING_CAPTURES,
    TRAINING_CAPTURES_DIR,
    USE_TRAINING_RAINING,
    TRAINING_RAINING_DIR,
    SENSOR_POST_ENABLED,
    SENSOR_FILTER_ENABLED,
    SENSOR_FILTER_WINDOW_SIZE,
    SENSOR_FILTER_MIN_VALID_SAMPLES,
    SENSOR_FILTER_MIN_CM,
    SENSOR_FILTER_MAX_CM,
    SENSOR_FILTER_MODZ_THRESHOLD,
    SENSOR_FILTER_ZERO_MAD_TOLERANCE_CM,
    SENSOR_FILTER_REBASELINE_OUTLIER_STREAK,
    SENSOR_FILTER_REBASELINE_SPREAD_MAX_CM,
    FRAME_QUALITY_CHECK_ENABLED,
    SERVER_URL,
    WEBSOCKET_SERVER_URL,
    RISK_LED_ENABLED,
    RISK_SCORE_API_URL,
    RISK_SCORE_POLL_INTERVAL,
)
from camera import (
    PersistentCamera,
    build_ir_status_image,
    get_ir_status_snapshot,
    force_night_vision,
    is_night_sleep_hours,
    is_twilight_hours,
)
from frame_quality import get_frame_quality_metrics, is_frame_usable, is_frame_dark, is_frame_obscured
from sensor import get_water_level, update_risk_led, water_level_to_risk_score
from uploader import upload_image
from water_level_filter import WaterLevelFilter
from network import get_wifi_signal_strength


try:
    import websocket as _websocket
    WEBSOCKET_AVAILABLE = True
except ImportError:
    WEBSOCKET_AVAILABLE = False


logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Shared HTTP session for connection reuse / keep-alive
_http_session = requests.Session()

# Track active API polling status to prevent race conditions with sensor fallback LED updates
api_last_success_time = 0.0

_TEST_IMAGE_INDEX = 0

# ── Image-source registry ────────────────────────────────────────────────────
# Build an ordered list of (label, directory) pairs for all enabled static
# image sources.  Priority: test_images → training_captures → training_raining.
# Each source is served round-robin; when multiple are active they are visited
# in the order below (training_captures exhausted before training_raining).
_IMAGE_SOURCES: list[tuple[str, str]] = []
if USE_TEST_IMAGES:
    _IMAGE_SOURCES.append(("test_images", TEST_IMAGES_DIR))
if USE_TRAINING_CAPTURES:
    _IMAGE_SOURCES.append(("training_captures", TRAINING_CAPTURES_DIR))
if USE_TRAINING_RAINING:
    _IMAGE_SOURCES.append(("training_raining", TRAINING_RAINING_DIR))

_USE_STATIC_IMAGES = bool(_IMAGE_SOURCES)


def _load_images_from_dir(directory: str) -> list[Path]:
    """Return sorted list of image paths inside *directory*."""
    image_dir = Path(directory)
    if not image_dir.exists() or not image_dir.is_dir():
        return []
    allowed = {".jpg", ".jpeg", ".png"}
    images = [
        p
        for p in image_dir.rglob("*")
        if p.is_file() and p.suffix.lower() in allowed
    ]
    return sorted(images, key=lambda p: p.relative_to(image_dir).as_posix().lower())


# Per-source image lists and cycling indices.
_SOURCE_IMAGES: dict[str, list[Path]] = {
    label: _load_images_from_dir(directory)
    for label, directory in _IMAGE_SOURCES
}
_SOURCE_INDICES: dict[str, int] = {label: 0 for label, _ in _IMAGE_SOURCES}


_GLOBAL_SOURCE_INDEX = 0


def _next_static_image() -> tuple[str, Path] | tuple[None, None]:
    """Return the next (source_label, image_path) pair cycling across all
    enabled sources in round-robin order.  Returns (None, None) when no
    images are available."""
    global _GLOBAL_SOURCE_INDEX
    num_sources = len(_IMAGE_SOURCES)
    if num_sources == 0:
        return None, None

    # Try each source starting from the next one in global sequence.
    for _ in range(num_sources):
        current_source_idx = _GLOBAL_SOURCE_INDEX % num_sources
        _GLOBAL_SOURCE_INDEX += 1  # Advance for the next call

        label, _ = _IMAGE_SOURCES[current_source_idx]
        images = _SOURCE_IMAGES.get(label, [])
        if not images:
            continue

        idx = _SOURCE_INDICES[label]
        path = images[idx % len(images)]
        _SOURCE_INDICES[label] = idx + 1
        return label, path

    return None, None


def _safe_ws_url(url):
    """Return scheme+host+port only — strips userinfo, path, query, and fragment."""
    try:
        if not isinstance(url, str):
            return "<invalid url>"
        p = urlparse(url)
        # netloc may contain 'user:pass@host:port'; keep only 'host:port'
        host_port = p.hostname or ""
        if p.port:
            host_port = f"{host_port}:{p.port}"
        return urlunparse((p.scheme, host_port, "", "", "", ""))
    except Exception:
        return "<invalid url>"


def _format_frame_metrics(metrics):
    if not metrics:
        return "metrics=unavailable"
    return (
        f"brightness={metrics['brightness']:.2f} "
        f"contrast_stddev={metrics['contrast_stddev']:.2f} "
        f"laplacian_var={metrics['laplacian_var']:.2f}"
    )


def _send_precapture_status_image() -> None:
    """Optionally send an IR/day-night status image before each regular frame."""
    if not CAMERA_SEND_PRECAPTURE_STATUS_IMAGE:
        return

    status_path = None
    try:
        status_snapshot = get_ir_status_snapshot()
        status_path = build_ir_status_image()

        url = None
        if ENABLE_CLOUDINARY_UPLOAD:
            url = upload_image(status_path)
            if url is None:
                logger.warning("[CAMERA] Failed to upload pre-capture status image")

        if ENABLE_WEBSOCKET_SEND:
            ws_ok = send_image_websocket(
                status_path,
                cloudinary_url=url,
                extra_metadata={
                    "frame_role": "pre_capture_status",
                    "ir_status": status_snapshot,
                },
            )
            if not ws_ok and not get_ws_client().refused:
                logger.warning("[CAMERA] WebSocket send failed for pre-capture status image")

        logger.info(
            "[CAMERA] Pre-capture status sent "
            f"(phase={status_snapshot['phase']} ir_pass_expected={status_snapshot['ir_pass_expected']})"
        )
    except Exception as e:
        logger.error(f"[CAMERA] Failed to build/send pre-capture status image: {e}")
    finally:
        if status_path and os.path.exists(status_path):
            try:
                os.remove(status_path)
            except Exception as cleanup_err:
                logger.warning(f"Failed to clean up {status_path}: {cleanup_err}")


# Wait after the server refuses the camera socket: doubles per refusal up to the max.
WS_REFUSED_RETRY_INITIAL_S = 5.0
WS_REFUSED_RETRY_MAX_S = 60.0


class PersistentWebSocketClient:
    """Maintains a persistent WebSocket connection to avoid repeated TLS handshakes."""

    def __init__(
        self,
        url: str,
        sensor_device_id: int = SENSOR_DEVICE_ID,
        send_metadata_first: bool = WS_SEND_METADATA_FIRST,
        ping_interval: int = WS_PING_INTERVAL,
        ping_timeout: int = WS_PING_TIMEOUT,
        max_connection_age_s: float = WS_MAX_CONNECTION_AGE_S,
        ws_module = _websocket,
    ):
        self.url = url
        self.sensor_device_id = sensor_device_id
        self.send_metadata_first = send_metadata_first
        self.ping_interval = ping_interval
        self.ping_timeout = ping_timeout
        self.max_connection_age_s = max_connection_age_s
        self.ws_module = ws_module
        self._ws = None
        self._connected_at = 0.0
        self._last_ping_time = 0.0
        self._refused_wait_s = 0.0
        self._next_attempt_at = 0.0
        self._lock = threading.Lock()
        self._reader_thread = None
        self._stop_reader = threading.Event()

    def _get_exceptions(self):
        timeout_exc = getattr(self.ws_module, "WebSocketTimeoutException", ()) if self.ws_module else ()
        closed_exc = getattr(self.ws_module, "WebSocketConnectionClosedException", ()) if self.ws_module else ()
        return timeout_exc, closed_exc

    def _start_reader_locked(self):
        if self._reader_thread is not None and self._reader_thread.is_alive():
            return
        self._stop_reader.clear()
        self._reader_thread = threading.Thread(
            target=self._reader_worker,
            name="ws-reader",
            daemon=True,
        )
        self._reader_thread.start()

    def _reader_worker(self):
        ws_timeout_exc, ws_closed_exc = self._get_exceptions()
        while not self._stop_reader.is_set():
            ws = self._ws
            if ws is None or not getattr(ws, "connected", True):
                if self._stop_reader.wait(0.5):
                    break
                continue

            # Periodically send a PING to the server if ping_interval > 0
            now = time.monotonic()
            if self.ping_interval > 0 and (now - self._last_ping_time) >= self.ping_interval:
                with self._lock:
                    if self._ws is ws and getattr(ws, "connected", True):
                        try:
                            if hasattr(ws, "ping"):
                                ws.ping()
                            self._last_ping_time = now
                        except Exception as e:
                            logger.debug(f"[WS] Heartbeat ping failed: {e}")
                            self._close_locked()
                            continue

            try:
                # Read from socket with a short timeout so we auto-reply to server PING frames
                if hasattr(ws, "settimeout"):
                    ws.settimeout(2.0)
                if hasattr(ws, "recv"):
                    msg = ws.recv()
                    if msg:
                        logger.debug(f"[WS] Message received from server: {str(msg)[:80]}")
                        self._handle_incoming_message(msg)
            except (ws_timeout_exc, socket.timeout, TimeoutError):
                continue
            except (ws_closed_exc, OSError, Exception) as e:
                if not self._stop_reader.is_set():
                    logger.debug(f"[WS] Remote connection ended: {e}")
                    with self._lock:
                        if self._ws is ws:
                            self._close_locked()
                break

    def _handle_incoming_message(self, msg):
        """Parse incoming push notifications/commands from backend (e.g. risk score updates)."""
        global api_last_success_time
        if not msg:
            return
        try:
            data = json.loads(msg) if isinstance(msg, (str, bytes, bytearray)) else msg
            if isinstance(data, dict):
                score = data.get("risk_score")
                if score is None and data.get("type") in ("risk_score", "risk_update", "risk"):
                    score = data.get("score")
                if score is not None:
                    try:
                        score_val = float(score)
                        api_last_success_time = time.monotonic()
                        update_risk_led(score_val)
                        logger.info(f"[WS] Real-time risk score update received via WebSocket: {score_val}")
                    except (ValueError, TypeError) as parse_err:
                        logger.warning(f"[WS] Invalid score value in risk push message: {parse_err}")
        except Exception as e:
            logger.debug(f"[WS] Non-JSON or unhandled message from server: {e}")

    def _close_locked(self):
        if self._ws is not None:
            try:
                self._ws.close()
            except Exception:
                pass
            self._ws = None
        self._connected_at = 0.0

    def close(self):
        self._stop_reader.set()
        with self._lock:
            self._close_locked()

    @property
    def refused(self) -> bool:
        """True from a refused connection until the next successful one."""
        return self._refused_wait_s > 0

    def _record_refusal_locked(self, reason):
        self._refused_wait_s = min(
            max(self._refused_wait_s * 2, WS_REFUSED_RETRY_INITIAL_S), WS_REFUSED_RETRY_MAX_S
        )
        self._next_attempt_at = time.monotonic() + self._refused_wait_s
        logger.error(f"[WS] Connection refused ({reason}), next try in {self._refused_wait_s:.0f}s")

    def _get_connection_locked(self):
        """Return active WebSocket connection or establish a new one (must hold self._lock)."""
        if not WEBSOCKET_AVAILABLE or not self.url or not self.ws_module:
            return None

        if self._ws is not None:
            now = time.monotonic()
            if self.max_connection_age_s > 0 and (now - self._connected_at) >= self.max_connection_age_s:
                logger.debug(
                    f"[WS] Refreshing connection before cloud timeout (age: {now - self._connected_at:.1f}s)"
                )
                self._close_locked()
            elif getattr(self._ws, "connected", True):
                return self._ws
            else:
                self._close_locked()

        if self.refused and time.monotonic() < self._next_attempt_at:
            return None

        ws_timeout_exc, ws_closed_exc = self._get_exceptions()

        try:
            logger.debug(f"[WS] Connecting to {_safe_ws_url(self.url)}...")
            # The library resends the key to the new address when it follows a redirect.
            extra_kwargs = {"redirect_limit": 0}
            if self.ping_interval > 0:
                extra_kwargs["ping_interval"] = self.ping_interval
                extra_kwargs["ping_timeout"] = self.ping_timeout
            if IOT_API_KEY:
                extra_kwargs["header"] = {"x-api-key": IOT_API_KEY}
            elif not self.refused:
                logger.warning("[WS] IOT_API_KEY is not set; connection may be rejected with 403")
            ws = self.ws_module.create_connection(self.url, timeout=10, **extra_kwargs)
            # websocket-client up to 1.9.0 reports an unfollowed redirect as a successful connection.
            status = ws.getstatus()
            if status != 101:
                ws.shutdown()
                self._record_refusal_locked(f"HTTP {status}")
                return None
            self._ws = ws
            self._refused_wait_s = 0.0
            self._connected_at = time.monotonic()
            self._last_ping_time = time.monotonic()
            self._start_reader_locked()
            logger.info(f"[WS] Connected to {_safe_ws_url(self.url)}")
            return self._ws
        except ws_timeout_exc:
            logger.error(f"[WS] Connection timed out: {_safe_ws_url(self.url)}")
        except ws_closed_exc as e:
            logger.error(f"[WS] Connection closed unexpectedly during connect: {e}")
        except OSError as e:
            logger.error(f"[WS] Network error connecting to {_safe_ws_url(self.url)}: {e}")
        except Exception as e:
            status = getattr(e, "status_code", None)
            if status is not None:
                self._record_refusal_locked(f"HTTP {status}")
            elif "Redirect limit exhausted" in str(e):
                # websocket-client 1.9.1+ raises this for an unfollowed redirect, with no status code.
                self._record_refusal_locked("redirect")
            else:
                logger.error(f"[WS] Failed to connect: {e}")

        self._ws = None
        self._connected_at = 0.0
        return None

    def matches_config(
        self,
        url: str,
        sensor_device_id: int,
        send_metadata_first: bool,
        ws_module,
    ) -> bool:
        """Check if active client instance matches current runtime configuration."""
        return (
            self.url == url
            and self.sensor_device_id == sensor_device_id
            and self.send_metadata_first == send_metadata_first
            and self.ws_module is ws_module
        )

    def get_connection(self):
        """Thread-safe public getter for active connection."""
        with self._lock:
            return self._get_connection_locked()

    def send(self, image_path, cloudinary_url=None, extra_metadata=None):
        if not WEBSOCKET_AVAILABLE:
            logger.warning("[WS] websocket-client not installed — skipping WebSocket send")
            return False
        if not self.url:
            logger.debug("[WS] WEBSOCKET_SERVER_URL not set — skipping WebSocket send")
            return False

        try:
            with open(image_path, "rb") as f:
                image_data = f.read()
        except OSError as e:
            logger.error(f"[WS] Failed to read image file {image_path}: {e}")
            return False

        ws_timeout_exc, ws_closed_exc = self._get_exceptions()

        with self._lock:
            for attempt in range(2):
                ws = self._get_connection_locked()
                if ws is None:
                    return False

                metadata = {
                    "type": "image",
                    "sensor_device_id": self.sensor_device_id,
                    "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "filename": os.path.basename(image_path),
                    "size": len(image_data),
                    "cloudinary_url": cloudinary_url,
                }
                if extra_metadata:
                    metadata.update(extra_metadata)

                try:
                    if self.send_metadata_first:
                        ws.send(json.dumps(metadata))
                    ws.send_binary(image_data)

                    retry_tag = " (retry succeeded)" if attempt > 0 else ""
                    logger.info(
                        f"[WS] Sent image ({len(image_data):,} bytes) to {_safe_ws_url(self.url)} "
                        f"(metadata_first={self.send_metadata_first}){retry_tag}"
                    )
                    return True
                except (ws_timeout_exc, ws_closed_exc, OSError, Exception) as e:
                    self._close_locked()
                    if attempt == 0:
                        logger.warning(
                            f"[WS] Connection dropped during send ({e}), reconnecting immediately for retry..."
                        )
                        continue
                    else:
                        logger.error(f"[WS] Failed to send image after reconnect retry: {e}")
                        return False

        return False


_ws_client: PersistentWebSocketClient | None = None


def get_ws_client() -> PersistentWebSocketClient:
    global _ws_client
    if _ws_client is None or not _ws_client.matches_config(
        url=WEBSOCKET_SERVER_URL,
        sensor_device_id=SENSOR_DEVICE_ID,
        send_metadata_first=WS_SEND_METADATA_FIRST,
        ws_module=_websocket,
    ):
        if _ws_client is not None:
            _ws_client.close()
        _ws_client = PersistentWebSocketClient(
            url=WEBSOCKET_SERVER_URL,
            sensor_device_id=SENSOR_DEVICE_ID,
            send_metadata_first=WS_SEND_METADATA_FIRST,
            ws_module=_websocket,
        )
    return _ws_client


def close_ws_client():
    """Close active WebSocket connection and terminate its reader thread."""
    global _ws_client
    if _ws_client is not None:
        try:
            _ws_client.close()
        except Exception:
            pass
        _ws_client = None


def send_image_websocket(image_path, cloudinary_url=None, extra_metadata=None):
    """Send captured image to WebSocket server using a persistent connection.

    Protocol:
      1. Text frame — JSON metadata (device ID, timestamp, file size, cloudinary URL).
      2. Binary frame — raw JPEG bytes.

    The server can use the metadata to associate the binary blob with the
    correct device/reading before the binary frame arrives.
    """
    client = get_ws_client()
    return client.send(image_path, cloudinary_url=cloudinary_url, extra_metadata=extra_metadata)

stop_event = threading.Event()


water_level_filter = WaterLevelFilter(
    enabled=SENSOR_FILTER_ENABLED,
    window_size=SENSOR_FILTER_WINDOW_SIZE,
    min_valid_samples=SENSOR_FILTER_MIN_VALID_SAMPLES,
    min_cm=SENSOR_FILTER_MIN_CM,
    max_cm=SENSOR_FILTER_MAX_CM,
    modz_threshold=SENSOR_FILTER_MODZ_THRESHOLD,
    zero_mad_tolerance_cm=SENSOR_FILTER_ZERO_MAD_TOLERANCE_CM,
    rebaseline_outlier_streak=SENSOR_FILTER_REBASELINE_OUTLIER_STREAK,
    rebaseline_spread_max_cm=SENSOR_FILTER_REBASELINE_SPREAD_MAX_CM,
)


def signal_handler(sig, frame):
    logger.info("Shutdown requested")
    stop_event.set()
    close_ws_client()
    try:
        _http_session.close()
    except Exception:
        pass


def sensor_loop():
    """Read the JSN-SR04 and POST to the server at SENSOR_INTERVAL."""
    _rate = f"{1 / SENSOR_INTERVAL:.1f}" if SENSOR_INTERVAL else "∞"
    logger.info(
        f"[SENSOR] Loop started — interval={SENSOR_INTERVAL}s "
        f"({_rate} reading/s)"
    )
    # The short retry delay ensures that if a reading is dropped (e.g., as an outlier),
    # we quickly sample again to feed the filter and rebaseline if necessary,
    # rather than waiting a full SENSOR_INTERVAL.
    retry_delay = min(2.0, SENSOR_INTERVAL if SENSOR_INTERVAL > 0 else 2.0)

    while not stop_event.is_set():
        t0 = time.monotonic()
        valid_reading = False

        while not valid_reading and not stop_event.is_set():
            try:
                level = get_water_level()
                if level is None:
                    logger.warning("Failed to read water level, retrying...")
                else:
                    filtered_level, filter_status = water_level_filter.process(level)
                    if filtered_level is None:
                        logger.warning(
                            f"[SENSOR] Dropped raw level={level}cm (reason={filter_status}), retrying..."
                        )
                    else:
                        valid_reading = True
                        # Drive state-based risk LEDs via water-level fallback,
                        # but ONLY if the API is not configured or has been failing/unreachable.
                        now = time.monotonic()
                        api_timeout = (RISK_SCORE_POLL_INTERVAL or 10.0) * 2.5
                        api_is_failing = (now - api_last_success_time) > api_timeout

                        if not RISK_SCORE_API_URL or api_is_failing:
                            risk_score = water_level_to_risk_score(filtered_level)
                            if risk_score is not None:
                                update_risk_led(risk_score)
                        logger.info(
                            f"[SENSOR] Local reading raw={level}cm filtered={filtered_level:.2f}cm "
                            f"device={SENSOR_DEVICE_ID} filter={filter_status}"
                        )

                        if not SENSOR_POST_ENABLED:
                            break

                        try:
                            headers = {}
                            if IOT_API_KEY:
                                headers["x-api-key"] = IOT_API_KEY
                            else:
                                logger.warning("[SENSOR] IOT_API_KEY is not set; request may be rejected with 401")

                            payload = {
                                "sensor_device_id": SENSOR_DEVICE_ID,
                                "raw_distance_cm": round(level, 2),
                                "signal_strength": get_wifi_signal_strength(),
                                "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                            }
                            response = _http_session.post(SERVER_URL, json=payload, headers=headers, timeout=5)
                            if response.status_code == 429:
                                logger.warning(
                                    "[SENSOR] API rate-limited (429). "
                                    "Keeping local logs and retrying next cycle."
                                )
                            else:
                                response.raise_for_status()
                                logger.info(
                                    f"Sensor posted: raw={level}cm filtered={filtered_level:.2f}cm "
                                    f"device={SENSOR_DEVICE_ID} filter={filter_status}"
                                )
                        except requests.exceptions.Timeout:
                            logger.error(f"Timeout posting sensor data to {SERVER_URL}")
                        except requests.exceptions.RequestException as e:
                            if hasattr(e, "response") and e.response is not None:
                                logger.error(
                                    f"Sensor post failed: status={e.response.status_code} "
                                    f"body={e.response.text}"
                                )
                            else:
                                logger.error(f"Sensor post failed: {e}")
            except Exception as e:
                logger.error(f"Sensor loop error: {e}")

            if not valid_reading:
                stop_event.wait(retry_delay)

        # Sleep for the remainder of the interval; wake immediately on shutdown.
        elapsed = time.monotonic() - t0
        stop_event.wait(max(0.0, SENSOR_INTERVAL - elapsed))


def _evaluate_and_gate_frame(path: str, context_label: str = "") -> bool:
    """Assess frame quality, trigger night vision if dark/obscured, and gate unusable frames.

    Returns True if frame is usable and should be sent/uploaded, False if dropped.
    """
    in_twilight = is_twilight_hours()

    # During normal daylight and when quality checks are disabled, bypass OpenCV completely (0% CPU)
    if not in_twilight and not FRAME_QUALITY_CHECK_ENABLED:
        return True

    metrics = get_frame_quality_metrics(path)
    if in_twilight and metrics and is_frame_dark(metrics):
        tag = f" [{context_label}]" if context_label else ""
        logger.info(
            f"[CAMERA] Darkness detected during twilight transition{tag} "
            f"(brightness={metrics['brightness']:.1f}) — skipping frame"
        )
        return False

    if metrics and (is_frame_dark(metrics) or is_frame_obscured(metrics)):
        force_night_vision()
        logger.info(
            f"[CAMERA] Environment dark/obscured — activated night vision "
            f"(brightness={metrics['brightness']:.1f} contrast={metrics['contrast_stddev']:.1f} "
            f"laplacian={metrics['laplacian_var']:.1f})"
        )

    if FRAME_QUALITY_CHECK_ENABLED and not is_frame_usable(path):
        tag = f" [{context_label}]" if context_label else ""
        logger.warning(
            f"[CAMERA] Dropped frame {path}{tag} (quality gate): "
            f"{_format_frame_metrics(metrics)}"
        )
        return False
    return True


def camera_loop():
    """Capture frames, upload to Cloudinary, and stream via WebSocket at CAMERA_INTERVAL.

    The camera is opened once via PersistentCamera and stays open for the
    lifetime of the loop, avoiding the 2-second AEC/AWB warm-up on every
    frame.
    """
    _fps = f"{1 / CAMERA_INTERVAL:.1f}" if CAMERA_INTERVAL else "∞"
    logger.info(
        f"[CAMERA] Loop started — interval={CAMERA_INTERVAL}s "
        f"({_fps} fps)"
    )
    if _USE_STATIC_IMAGES:
        source_labels = ", ".join(label for label, _ in _IMAGE_SOURCES)
        logger.info(f"[CAMERA] Static image mode — sources (in order): {source_labels}")
        # Log per-source image counts so the user knows what will be served.
        for label, directory in _IMAGE_SOURCES:
            count = len(_SOURCE_IMAGES.get(label, []))
            logger.info(f"[CAMERA]   {label}: {count} image(s) from '{directory}/'")

        while not stop_event.is_set():
            if is_night_sleep_hours():
                close_ws_client()
                logger.info("[CAMERA] Night sleep active (19:00 - 06:00) — camera paused and WebSocket disconnected (60s deep sleep)")
                stop_event.wait(60.0)
                continue

            t0 = time.monotonic()
            path = None
            try:
                _send_precapture_status_image()
                source_label, path = _next_static_image()
                if path is None:
                    logger.warning("[CAMERA] No images available in any enabled source folder")
                else:
                    if not _evaluate_and_gate_frame(str(path), context_label=source_label):
                        stop_event.wait(max(0.0, CAMERA_INTERVAL - (time.monotonic() - t0)))
                        continue

                    url = None
                    if ENABLE_CLOUDINARY_UPLOAD:
                        url = upload_image(str(path))
                        if url is None:
                            logger.warning("Failed to upload image")

                    if ENABLE_WEBSOCKET_SEND:
                        ws_ok = send_image_websocket(
                            str(path),
                            cloudinary_url=url,
                            extra_metadata={
                                "frame_role": "camera_frame",
                                "image_source": source_label,
                                "ir_status": get_ir_status_snapshot(),
                            },
                        )
                        if not ws_ok and not get_ws_client().refused:
                            logger.warning(f"[CAMERA] WebSocket send failed for {path}")
                    if url:
                        logger.info(f"Camera: uploaded [{source_label}] {url}")
            except Exception as e:
                logger.error(f"Camera loop error: {e}")

            stop_event.wait(max(0.0, CAMERA_INTERVAL - (time.monotonic() - t0)))
    else:
        with PersistentCamera() as cam:
            while not stop_event.is_set():
                if is_night_sleep_hours():
                    close_ws_client()
                    logger.info("[CAMERA] Night sleep active (19:00 - 06:00) — camera paused and WebSocket disconnected (60s deep sleep)")
                    stop_event.wait(60.0)
                    continue

                t0 = time.monotonic()
                path = None
                try:
                    _send_precapture_status_image()
                    path = cam.capture()

                    if not _evaluate_and_gate_frame(path):
                        stop_event.wait(max(0.0, CAMERA_INTERVAL - (time.monotonic() - t0)))
                        continue

                    url = None
                    if ENABLE_CLOUDINARY_UPLOAD:
                        url = upload_image(path)
                        if url is None:
                            logger.warning("Failed to upload image")

                    if ENABLE_WEBSOCKET_SEND:
                        ws_ok = send_image_websocket(
                            path,
                            cloudinary_url=url,
                            extra_metadata={
                                "frame_role": "camera_frame",
                                "ir_status": get_ir_status_snapshot(),
                            },
                        )
                        if not ws_ok and not get_ws_client().refused:
                            logger.warning(f"[CAMERA] WebSocket send failed for {path}")
                    if url:
                        logger.info(f"Camera: uploaded {url}")
                except Exception as e:
                    logger.error(f"Camera loop error: {e}")
                finally:
                    if path and os.path.exists(path):
                        try:
                            os.remove(path)
                        except Exception as cleanup_err:
                            logger.warning(f"Failed to clean up {path}: {cleanup_err}")

                stop_event.wait(max(0.0, CAMERA_INTERVAL - (time.monotonic() - t0)))


def risk_led_loop():
    """Poll the Fusion & Decision Engine API for combined risk score.

    Updates the RGB LED according to REQ-22.1/22.2/22.3.
    When the API is unreachable or not configured, the sensor_loop
    drives the LED via the water-level fallback instead.
    """
    if not RISK_SCORE_API_URL:
        logger.info(
            "[LED] RISK_SCORE_API_URL not configured — "
            "RGB LED will be driven by water-level fallback in sensor_loop"
        )
        return  # Nothing to poll; sensor_loop handles the LED.

    logger.info(
        f"[LED] Risk LED loop started — polling {RISK_SCORE_API_URL} "
        f"every {RISK_SCORE_POLL_INTERVAL}s"
    )
    headers = {}
    if IOT_API_KEY:
        headers["x-api-key"] = IOT_API_KEY

    global api_last_success_time

    while not stop_event.is_set():
        try:
            response = _http_session.get(
                RISK_SCORE_API_URL, headers=headers, timeout=5
            )
            response.raise_for_status()
            data = response.json()
            score = data.get("risk_score")
            if score is not None:
                api_last_success_time = time.monotonic()
                update_risk_led(score)
                logger.debug(f"[LED] API risk score={score}")
            else:
                logger.warning(
                    "[LED] API response missing 'risk_score' key"
                )
        except requests.exceptions.Timeout:
            logger.warning(
                "[LED] Risk score API timed out — holding last LED state"
            )
        except requests.exceptions.RequestException as e:
            logger.warning(
                f"[LED] Risk score API error: {e} — holding last LED state"
            )
        except Exception as e:
            logger.error(f"[LED] Unexpected error in risk LED loop: {e}")

        stop_event.wait(RISK_SCORE_POLL_INTERVAL)


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    sensor_thread = threading.Thread(target=sensor_loop, name="sensor", daemon=True)
    camera_thread = threading.Thread(target=camera_loop, name="camera", daemon=True)
    risk_led_thread = threading.Thread(target=risk_led_loop, name="risk_led", daemon=True)

    risk_led_mode = (
        "disabled"
        if not RISK_LED_ENABLED
        else ("API" if RISK_SCORE_API_URL else "water-level fallback")
    )
    logger.info(
        f"AGOS starting — sensor={SENSOR_INTERVAL}s interval, "
        f"camera={CAMERA_INTERVAL}s interval "
        f"({f'{1 / CAMERA_INTERVAL:.1f}' if CAMERA_INTERVAL else '∞'} fps), "
        f"RISK_LED={risk_led_mode}"
    )
    sensor_thread.start()
    camera_thread.start()
    risk_led_thread.start()

    # Block the main thread until all workers exit after stop_event is set.
    sensor_thread.join()
    camera_thread.join()
    risk_led_thread.join()
    close_ws_client()
    try:
        _http_session.close()
    except Exception:
        pass
    logger.info("AGOS stopped.")
