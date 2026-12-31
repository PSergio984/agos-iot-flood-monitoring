import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from websocket import WebSocketBadStatusException, WebSocketException

import config
import main



class FakeWS:
    def __init__(self, should_fail=False):
        self.frames = []
        self.closed = False
        self.connected = True
        self.should_fail = should_fail

    def send(self, payload):
        if self.should_fail:
            raise OSError("broken pipe")
        self.frames.append(("text", payload))

    def send_binary(self, payload):
        if self.should_fail:
            raise OSError("broken pipe")
        self.frames.append(("binary", payload))

    def ping(self):
        if self.should_fail:
            raise OSError("broken pipe")

    def settimeout(self, timeout):
        pass

    def recv(self):
        return None

    def getstatus(self):
        return 101

    def close(self):
        self.closed = True
        self.connected = False


class FakeWebsocketModule:
    class WebSocketTimeoutException(Exception):
        pass

    class WebSocketConnectionClosedException(Exception):
        pass

    def __init__(self, fake_ws=None, create_fn=None):
        self.fake_ws = fake_ws or FakeWS()
        self.create_fn = create_fn

    def create_connection(self, _url, timeout, **kwargs):
        if self.create_fn:
            try:
                return self.create_fn(_url, timeout, **kwargs)
            except TypeError:
                return self.create_fn(_url, timeout)
        assert timeout == 10
        return self.fake_ws


def test_safe_ws_url_strips_sensitive_parts():
    url = "wss://user:pass@example.com:9000/ws/path?a=1#frag"
    assert main._safe_ws_url(url) == "wss://example.com:9000"


def test_safe_ws_url_invalid_value():
    assert main._safe_ws_url(None) == "<invalid url>"


def test_send_image_websocket_returns_false_when_ws_lib_unavailable(monkeypatch, tmp_path):
    image = tmp_path / "img.jpg"
    image.write_bytes(b"abc")

    monkeypatch.setattr(main, "WEBSOCKET_AVAILABLE", False)
    monkeypatch.setattr(main, "WEBSOCKET_SERVER_URL", "ws://localhost:8000/ws")

    assert main.send_image_websocket(str(image)) is False


def test_send_image_websocket_returns_false_when_url_missing(monkeypatch, tmp_path):
    image = tmp_path / "img.jpg"
    image.write_bytes(b"abc")

    monkeypatch.setattr(main, "WEBSOCKET_AVAILABLE", True)
    monkeypatch.setattr(main, "WEBSOCKET_SERVER_URL", "")

    assert main.send_image_websocket(str(image)) is False


def test_send_image_websocket_success(monkeypatch, tmp_path):
    image = tmp_path / "img.jpg"
    image.write_bytes(b"jpeg-bytes")

    fake_ws = FakeWS()
    fake_module = FakeWebsocketModule(fake_ws)

    monkeypatch.setattr(main, "_websocket", fake_module)
    monkeypatch.setattr(main, "WEBSOCKET_AVAILABLE", True)
    monkeypatch.setattr(main, "WEBSOCKET_SERVER_URL", "ws://localhost:9000/ws")
    monkeypatch.setattr(main, "WS_SEND_METADATA_FIRST", True)

    assert main.send_image_websocket(
        str(image),
        cloudinary_url="https://cdn/x.jpg",
        extra_metadata={"frame_role": "camera_frame", "phase": "day"},
    ) is True
    # Connection stays open persistently
    assert fake_ws.closed is False
    assert len(fake_ws.frames) == 2

    frame_type, text_payload = fake_ws.frames[0]
    assert frame_type == "text"
    metadata = json.loads(text_payload)
    assert metadata["type"] == "image"
    assert metadata["filename"] == Path(image).name
    assert metadata["cloudinary_url"] == "https://cdn/x.jpg"
    assert metadata["frame_role"] == "camera_frame"
    assert metadata["phase"] == "day"

    frame_type, binary_payload = fake_ws.frames[1]
    assert frame_type == "binary"
    assert binary_payload == b"jpeg-bytes"

    # Verify closing the client explicitly closes the underlying socket
    main.get_ws_client().close()
    assert fake_ws.closed is True


def test_send_image_websocket_binary_only_mode(monkeypatch, tmp_path):
    image = tmp_path / "img.jpg"
    image.write_bytes(b"jpeg-bytes")

    fake_ws = FakeWS()
    fake_module = FakeWebsocketModule(fake_ws)

    monkeypatch.setattr(main, "_websocket", fake_module)
    monkeypatch.setattr(main, "WEBSOCKET_AVAILABLE", True)
    monkeypatch.setattr(main, "WEBSOCKET_SERVER_URL", "ws://localhost:9000/ws")
    monkeypatch.setattr(main, "WS_SEND_METADATA_FIRST", False)

    assert main.send_image_websocket(str(image), cloudinary_url="https://cdn/x.jpg") is True
    assert fake_ws.closed is False
    assert fake_ws.frames == [("binary", b"jpeg-bytes")]
    main.get_ws_client().close()
    assert fake_ws.closed is True


def test_send_image_websocket_reuses_connection(monkeypatch, tmp_path):
    image1 = tmp_path / "img1.jpg"
    image1.write_bytes(b"frame-1")
    image2 = tmp_path / "img2.jpg"
    image2.write_bytes(b"frame-2")

    connect_count = 0
    fake_ws = FakeWS()

    def _create(_url, timeout, **kwargs):
        nonlocal connect_count
        connect_count += 1
        return fake_ws

    fake_module = FakeWebsocketModule(fake_ws, create_fn=_create)

    monkeypatch.setattr(main, "_websocket", fake_module)
    monkeypatch.setattr(main, "WEBSOCKET_AVAILABLE", True)
    monkeypatch.setattr(main, "WEBSOCKET_SERVER_URL", "ws://localhost:9000/ws")
    monkeypatch.setattr(main, "WS_SEND_METADATA_FIRST", False)

    assert main.send_image_websocket(str(image1)) is True
    assert main.send_image_websocket(str(image2)) is True
    # create_connection should be called once, reusing persistent connection
    assert connect_count == 1
    assert len(fake_ws.frames) == 2
    main.get_ws_client().close()


def test_send_image_websocket_timeout_path(monkeypatch, tmp_path):
    image = tmp_path / "img.jpg"
    image.write_bytes(b"jpeg-bytes")

    def _timeout(_url, _timeout, **kwargs):
        raise FakeWebsocketModule.WebSocketTimeoutException("timeout")

    fake_module = FakeWebsocketModule(create_fn=_timeout)

    monkeypatch.setattr(main, "_websocket", fake_module)
    monkeypatch.setattr(main, "WEBSOCKET_AVAILABLE", True)
    monkeypatch.setattr(main, "WEBSOCKET_SERVER_URL", "ws://localhost:9000/ws")

    assert main.send_image_websocket(str(image)) is False


def test_send_image_websocket_closed_connection_path(monkeypatch, tmp_path):
    image = tmp_path / "img.jpg"
    image.write_bytes(b"jpeg-bytes")

    def _closed(_url, _timeout, **kwargs):
        raise FakeWebsocketModule.WebSocketConnectionClosedException("closed")

    fake_module = FakeWebsocketModule(create_fn=_closed)

    monkeypatch.setattr(main, "_websocket", fake_module)
    monkeypatch.setattr(main, "WEBSOCKET_AVAILABLE", True)
    monkeypatch.setattr(main, "WEBSOCKET_SERVER_URL", "ws://localhost:9000/ws")

    assert main.send_image_websocket(str(image)) is False


def test_send_image_websocket_oserror_path(monkeypatch, tmp_path):
    image = tmp_path / "img.jpg"
    image.write_bytes(b"jpeg-bytes")

    fake_module = SimpleNamespace(
        WebSocketTimeoutException=RuntimeError,
        WebSocketConnectionClosedException=RuntimeError,
    )

    def _raise(_url, timeout, **kwargs):
        raise OSError("network down")

    fake_module.create_connection = _raise

    monkeypatch.setattr(main, "_websocket", fake_module)
    monkeypatch.setattr(main, "WEBSOCKET_AVAILABLE", True)
    monkeypatch.setattr(main, "WEBSOCKET_SERVER_URL", "ws://localhost:9000/ws")

    assert main.send_image_websocket(str(image)) is False


def test_send_image_websocket_reconnects_immediately_after_send_error(monkeypatch, tmp_path):
    image = tmp_path / "img.jpg"
    image.write_bytes(b"jpeg-bytes")

    socket_instances = [FakeWS(should_fail=True), FakeWS(should_fail=False)]

    def _create(_url, timeout, **kwargs):
        return socket_instances.pop(0)

    fake_module = FakeWebsocketModule(create_fn=_create)

    monkeypatch.setattr(main, "_websocket", fake_module)
    monkeypatch.setattr(main, "WEBSOCKET_AVAILABLE", True)
    monkeypatch.setattr(main, "WEBSOCKET_SERVER_URL", "ws://localhost:9000/ws")
    monkeypatch.setattr(main, "WS_SEND_METADATA_FIRST", False)

    # First send encounters broken pipe on 1st socket, reconnects immediately to 2nd socket, and succeeds
    assert main.send_image_websocket(str(image)) is True
    main.get_ws_client().close()


def test_send_image_websocket_fails_if_reconnect_also_fails(monkeypatch, tmp_path):
    image = tmp_path / "img.jpg"
    image.write_bytes(b"jpeg-bytes")

    socket_instances = [FakeWS(should_fail=True), FakeWS(should_fail=True)]

    def _create(_url, timeout, **kwargs):
        return socket_instances.pop(0)

    fake_module = FakeWebsocketModule(create_fn=_create)

    monkeypatch.setattr(main, "_websocket", fake_module)
    monkeypatch.setattr(main, "WEBSOCKET_AVAILABLE", True)
    monkeypatch.setattr(main, "WEBSOCKET_SERVER_URL", "ws://localhost:9000/ws")
    monkeypatch.setattr(main, "WS_SEND_METADATA_FIRST", False)

    # Both initial and retry fail -> returns False
    assert main.send_image_websocket(str(image)) is False
    main.get_ws_client().close()


def test_persistent_websocket_client_custom_parameters(tmp_path):
    image = tmp_path / "img.jpg"
    image.write_bytes(b"custom-bytes")

    fake_ws = FakeWS()
    fake_module = FakeWebsocketModule(fake_ws)

    client = main.PersistentWebSocketClient(
        url="ws://localhost:9999/ws",
        sensor_device_id=42,
        send_metadata_first=True,
        ws_module=fake_module,
    )

    assert client.send(str(image)) is True
    assert len(fake_ws.frames) == 2
    metadata = json.loads(fake_ws.frames[0][1])
    assert metadata["sensor_device_id"] == 42

    # Verify matches_config logic
    assert client.matches_config("ws://localhost:9999/ws", 42, True, fake_module) is True
    assert client.matches_config("ws://other:9999/ws", 42, True, fake_module) is False
    assert client.matches_config("ws://localhost:9999/ws", 99, True, fake_module) is False
    assert client.matches_config("ws://localhost:9999/ws", 42, False, fake_module) is False
    assert client.matches_config("ws://localhost:9999/ws", 42, True, None) is False

    client.close()


def test_persistent_websocket_client_concurrent_sends(tmp_path):
    import threading

    fake_ws = FakeWS()
    fake_module = FakeWebsocketModule(fake_ws)

    client = main.PersistentWebSocketClient(
        url="ws://localhost:9999/ws",
        sensor_device_id=1,
        send_metadata_first=True,
        ws_module=fake_module,
    )

    threads = []
    results = []

    def _worker(idx):
        img_path = tmp_path / f"img_{idx}.jpg"
        img_path.write_bytes(f"content-{idx}".encode())
        res = client.send(str(img_path))
        results.append(res)

    for i in range(10):
        t = threading.Thread(target=_worker, args=(i,))
        threads.append(t)
        t.start()

    for t in threads:
        t.join()

    assert all(results)
    assert len(results) == 10
    assert len(fake_ws.frames) == 20
    client.close()


def test_persistent_websocket_client_proactive_age_refresh(monkeypatch, tmp_path):
    image = tmp_path / "img.jpg"
    image.write_bytes(b"content")

    created_sockets = []

    def _create(_url, timeout, **kwargs):
        ws = FakeWS()
        created_sockets.append(ws)
        return ws

    fake_module = FakeWebsocketModule(create_fn=_create)

    client = main.PersistentWebSocketClient(
        url="ws://localhost:9999/ws",
        max_connection_age_s=10.0,
        ws_module=fake_module,
    )

    current_time = 1000.0
    monkeypatch.setattr(main.time, "monotonic", lambda: current_time)

    # 1st send: creates socket 1
    assert client.send(str(image)) is True
    assert len(created_sockets) == 1

    # 2nd send at +5s (age 5s < 10s): reuses socket 1
    current_time = 1005.0
    assert client.send(str(image)) is True
    assert len(created_sockets) == 1

    # 3rd send at +11s (age 11s >= 10s): proactively recycles socket 1 and creates socket 2
    current_time = 1011.0
    assert client.send(str(image)) is True
    assert len(created_sockets) == 2
    assert created_sockets[0].closed is True
    assert created_sockets[1].closed is False
    client.close()


def _make_ws_client(create_fn, **kwargs):
    return main.PersistentWebSocketClient(
        url="ws://localhost:9999/ws",
        ws_module=FakeWebsocketModule(create_fn=create_fn),
        **kwargs,
    )


def test_persistent_websocket_client_sends_device_key_header(monkeypatch):
    connect_kwargs = []

    def _create(_url, timeout, **kwargs):
        connect_kwargs.append(kwargs)
        return FakeWS()

    monkeypatch.setattr(main, "IOT_API_KEY", "dummy-key")
    client = _make_ws_client(_create)

    assert client.get_connection() is not None
    client.close()
    assert [kw.get("header") for kw in connect_kwargs] == [{"x-api-key": "dummy-key"}]


def test_persistent_websocket_client_warns_when_device_key_missing(monkeypatch, caplog):
    connect_kwargs = []

    def _create(_url, timeout, **kwargs):
        connect_kwargs.append(kwargs)
        return FakeWS()

    monkeypatch.setattr(main, "IOT_API_KEY", "")
    client = _make_ws_client(_create)

    with caplog.at_level("WARNING"):
        assert client.get_connection() is not None
    client.close()
    assert len(connect_kwargs) == 1
    assert "header" not in connect_kwargs[0]
    assert "[WS] IOT_API_KEY is not set" in caplog.text


def test_persistent_websocket_client_resends_device_key_on_every_reconnect(monkeypatch, tmp_path):
    image = tmp_path / "img.jpg"
    image.write_bytes(b"jpeg-bytes")
    headers = []
    # 1st socket breaks on send, 2nd is recycled by age, 3rd stays open
    sockets = [FakeWS(should_fail=True), FakeWS(), FakeWS()]

    def _create(_url, timeout, **kwargs):
        headers.append(kwargs.get("header"))
        return sockets.pop(0)

    current_time = 1000.0
    monkeypatch.setattr(main.time, "monotonic", lambda: current_time)
    monkeypatch.setattr(main, "IOT_API_KEY", "dummy-key")
    client = _make_ws_client(_create, max_connection_age_s=10.0)

    assert client.send(str(image)) is True
    current_time = 1011.0
    assert client.send(str(image)) is True
    client.close()
    assert headers == [{"x-api-key": "dummy-key"}] * 3


def test_persistent_websocket_client_refused_connection_does_not_log_key(monkeypatch, tmp_path, caplog):
    image = tmp_path / "img.jpg"
    image.write_bytes(b"jpeg-bytes")
    headers = []

    def _refuse(_url, timeout, **kwargs):
        headers.append(kwargs.get("header"))
        raise WebSocketBadStatusException("Handshake status 403 Forbidden", 403)

    monkeypatch.setattr(main, "IOT_API_KEY", "dummy-key")
    client = _make_ws_client(_refuse)

    with caplog.at_level("DEBUG"):
        assert client.send(str(image)) is False
    client.close()
    assert headers == [{"x-api-key": "dummy-key"}]
    assert "403" in caplog.text
    assert "dummy-key" not in caplog.text


def test_persistent_websocket_client_backs_off_after_refusals(monkeypatch, tmp_path, caplog):
    image = tmp_path / "img.jpg"
    image.write_bytes(b"jpeg-bytes")
    attempts = []
    refusing = True

    def _create(_url, timeout, **kwargs):
        attempts.append(current_time)
        if refusing:
            raise WebSocketBadStatusException(
                "Handshake status 403 Forbidden -+-+- {'server': 'resp-header'} -+-+- None", 403
            )
        return FakeWS()

    current_time = 1000.0
    monkeypatch.setattr(main.time, "monotonic", lambda: current_time)
    monkeypatch.setattr(main, "IOT_API_KEY", "dummy-key")
    client = _make_ws_client(_create, max_connection_age_s=0)

    with caplog.at_level("INFO"):
        for second in range(200):
            current_time = 1000.0 + second
            assert client.send(str(image)) is False
    assert [t - 1000.0 for t in attempts] == [0, 5, 15, 35, 75, 135, 195]
    assert len(caplog.records) == len(attempts)
    assert "HTTP 403" in caplog.text
    assert "resp-header" not in caplog.text

    # A successful connection resets the wait
    refusing = False
    current_time = 1255.0
    assert client.send(str(image)) is True
    client._close_locked()
    refusing = True
    attempts.clear()
    for second in range(6):
        current_time = 1300.0 + second
        assert client.send(str(image)) is False
    client.close()
    assert attempts == [1300.0, 1305.0]


def _return_redirect(_url, timeout, **kwargs):
    ws = FakeWS()
    ws.getstatus = lambda: 302
    ws.shutdown = ws.close
    return ws


def _raise_redirect(_url, timeout, **kwargs):
    raise WebSocketException("Redirect limit exhausted")


@pytest.mark.parametrize(
    "create_fn, reason",
    [(_return_redirect, "HTTP 302"), (_raise_redirect, "redirect")],
    ids=["websocket-client<=1.9.0", "websocket-client>=1.9.1"],
)
def test_persistent_websocket_client_treats_redirect_as_refusal(create_fn, reason, caplog):
    client = _make_ws_client(create_fn)

    assert client.get_connection() is None
    client.close()
    assert client.refused is True
    assert f"[WS] Connection refused ({reason}), next try in 5s" in caplog.text


def test_persistent_websocket_client_does_not_back_off_after_network_error(tmp_path):
    image = tmp_path / "img.jpg"
    image.write_bytes(b"jpeg-bytes")
    attempts = []

    def _create(_url, timeout, **kwargs):
        attempts.append(1)
        raise OSError("network unreachable")

    client = _make_ws_client(_create)
    assert client.send(str(image)) is False
    assert client.send(str(image)) is False
    client.close()
    assert len(attempts) == 2


def test_camera_loop_keeps_pace_and_logs_one_line_per_refusal(monkeypatch, tmp_path, caplog):
    image = tmp_path / "img.jpg"
    image.write_bytes(b"jpeg-bytes")
    status_image = tmp_path / "status.jpg"
    waits = []

    def _build_status_image():
        status_image.write_bytes(b"status")
        return str(status_image)

    def _refuse(_url, timeout, **kwargs):
        raise WebSocketBadStatusException("Handshake status 403 Forbidden", 403)

    main.close_ws_client()
    monkeypatch.setattr(main, "_websocket", FakeWebsocketModule(create_fn=_refuse))
    monkeypatch.setattr(main, "WEBSOCKET_AVAILABLE", True)
    monkeypatch.setattr(main, "WEBSOCKET_SERVER_URL", "ws://localhost:9000/ws")
    monkeypatch.setattr(main, "IOT_API_KEY", "dummy-key")
    monkeypatch.setattr(main, "ENABLE_WEBSOCKET_SEND", True)
    monkeypatch.setattr(main, "ENABLE_CLOUDINARY_UPLOAD", False)
    monkeypatch.setattr(main, "CAMERA_SEND_PRECAPTURE_STATUS_IMAGE", True)
    monkeypatch.setattr(main, "build_ir_status_image", _build_status_image)
    monkeypatch.setattr(main, "_USE_STATIC_IMAGES", True)
    monkeypatch.setattr(main, "_next_static_image", lambda: ("normal", image))
    monkeypatch.setattr(main, "_evaluate_and_gate_frame", lambda *a, **kw: True)
    monkeypatch.setattr(main, "is_night_sleep_hours", lambda: False)
    monkeypatch.setattr(main, "CAMERA_INTERVAL", 1.0)
    monkeypatch.setattr(main.time, "monotonic", lambda: 1000.0)
    monkeypatch.setattr(
        main, "stop_event", SimpleNamespace(is_set=lambda: len(waits) >= 3, wait=waits.append)
    )

    with caplog.at_level("INFO"):
        main.camera_loop()
    main.close_ws_client()

    assert waits == [1.0, 1.0, 1.0]
    socket_lines = [m for m in caplog.messages if "[WS]" in m or "WebSocket" in m]
    assert len(socket_lines) == 1
    assert "HTTP 403" in socket_lines[0]


def test_config_get_env_var(monkeypatch):
    import config

    monkeypatch.setenv("TEST_STR", "  hello  ")
    assert config.get_env_var("TEST_STR", "default") == "hello"

    monkeypatch.setenv("TEST_EMPTY", "   ")
    assert config.get_env_var("TEST_EMPTY", "default") == "default"

    monkeypatch.setenv("TEST_INT", "42")
    assert config.get_env_var("TEST_INT", "10", int) == 42

    monkeypatch.setenv("TEST_FLOAT", "3.14")
    assert config.get_env_var("TEST_FLOAT", "1.0", float) == 3.14

    monkeypatch.setenv("TEST_BOOL_TRUE", "yes")
    assert config.get_env_var("TEST_BOOL_TRUE", "false", bool) is True

    monkeypatch.setenv("TEST_BOOL_FALSE", "0")
    assert config.get_env_var("TEST_BOOL_FALSE", "true", bool) is False

    # Test alias list priority
    monkeypatch.delenv("TEST_ALIAS_PRIMARY", raising=False)
    monkeypatch.setenv("TEST_ALIAS_SECONDARY", "found_secondary")
    assert config.get_env_var(["TEST_ALIAS_PRIMARY", "TEST_ALIAS_SECONDARY"], "fallback") == "found_secondary"

    # Test invalid cast fallback
    monkeypatch.setenv("TEST_BAD_NUM", "not_a_number")
    assert config.get_env_var("TEST_BAD_NUM", "99", int) == 99


def test_backend_base_url_derives_rest_and_websocket_urls(monkeypatch):
    monkeypatch.setenv("BACKEND_BASE_URL", "https://example-backend.up.railway.app")
    monkeypatch.setenv("LOCATION_ID", "2")
    monkeypatch.setenv("CAMERA_DEVICE_ID", "3")
    monkeypatch.setenv("SERVER_URL", "")
    monkeypatch.setenv("WEBSOCKET_SERVER_URL", "")
    monkeypatch.setenv("RISK_SCORE_API_URL", "")

    import importlib
    importlib.reload(config)

    assert config.SERVER_URL == "https://example-backend.up.railway.app/api/v1/sensor-readings/record"
    assert config.RISK_SCORE_API_URL == "https://example-backend.up.railway.app/api/v1/iot/risk-score?location_id=2"
    assert config.WEBSOCKET_SERVER_URL == "wss://example-backend.up.railway.app/ws/rpi?camera_device_id=3&location_id=2"


def test_backend_base_url_local_http_derives_ws(monkeypatch):
    monkeypatch.setenv("BACKEND_BASE_URL", "http://192.168.1.14:8000")
    monkeypatch.setenv("LOCATION_ID", "1")
    monkeypatch.setenv("CAMERA_DEVICE_ID", "1")
    monkeypatch.setenv("SERVER_URL", "")
    monkeypatch.setenv("WEBSOCKET_SERVER_URL", "")

    import importlib
    importlib.reload(config)

    assert config.SERVER_URL == "http://192.168.1.14:8000/api/v1/sensor-readings/record"
    assert config.WEBSOCKET_SERVER_URL == "ws://192.168.1.14:8000/ws/rpi?camera_device_id=1&location_id=1"


def test_relative_risk_score_url_prepends_base_url(monkeypatch):
    monkeypatch.setenv("BACKEND_BASE_URL", "")
    monkeypatch.setenv("SERVER_URL", "https://example-backend.up.railway.app/api/v1/sensor-readings/record")
    monkeypatch.setenv("WEBSOCKET_SERVER_URL", "wss://example-backend.up.railway.app/ws/rpi?camera_device_id=1&location_id=1")
    monkeypatch.setenv("RISK_SCORE_API_URL", "/api/v1/iot/risk-score?location_id=1")

    import importlib
    importlib.reload(config)

    assert config.RISK_SCORE_API_URL == "https://example-backend.up.railway.app/api/v1/iot/risk-score?location_id=1"





def test_evaluate_and_gate_frame(monkeypatch, tmp_path):
    img = tmp_path / "frame.jpg"
    img.write_bytes(b"data")

    # Case 1: Normal usable frame in daytime with quality checks enabled
    monkeypatch.setattr(main, "is_twilight_hours", lambda: False)
    monkeypatch.setattr(main, "FRAME_QUALITY_CHECK_ENABLED", True)
    monkeypatch.setattr(main, "get_frame_quality_metrics", lambda p: {"brightness": 100.0, "contrast_stddev": 40.0, "laplacian_var": 200.0})
    monkeypatch.setattr(main, "is_frame_dark", lambda m: False)
    monkeypatch.setattr(main, "is_frame_obscured", lambda m: False)
    monkeypatch.setattr(main, "is_frame_usable", lambda p: True)

    assert main._evaluate_and_gate_frame(str(img), context_label="test") is True

    # Case 2: Daytime with quality check disabled -> 100% bypass without calling OpenCV metrics
    monkeypatch.setattr(main, "FRAME_QUALITY_CHECK_ENABLED", False)
    monkeypatch.setattr(main, "get_frame_quality_metrics", lambda p: (_ for _ in ()).throw(AssertionError("should not call OpenCV in daytime")))
    assert main._evaluate_and_gate_frame(str(img), context_label="test") is True

    # Case 3: Twilight active and scene is dark -> drops frame
    monkeypatch.setattr(main, "is_twilight_hours", lambda: True)
    monkeypatch.setattr(main, "get_frame_quality_metrics", lambda p: {"brightness": 5.0, "contrast_stddev": 2.0, "laplacian_var": 10.0})
    monkeypatch.setattr(main, "is_frame_dark", lambda m: True)
    assert main._evaluate_and_gate_frame(str(img), context_label="twilight") is False

    # Case 4: Twilight active and scene still has usable light -> passes frame
    monkeypatch.setattr(main, "is_frame_dark", lambda m: False)
    assert main._evaluate_and_gate_frame(str(img), context_label="twilight") is True



def test_persistent_websocket_heartbeat_worker(tmp_path):
    image = tmp_path / "img.jpg"
    image.write_bytes(b"heartbeat-test")

    pings = []

    class PingSpyWS(FakeWS):
        def ping(self):
            pings.append("ping")

    spy_ws = PingSpyWS()
    fake_module = FakeWebsocketModule(spy_ws)

    # ping_interval = 0.05s for super-fast test
    client = main.PersistentWebSocketClient(
        url="ws://localhost:9999/ws",
        ping_interval=0.05,
        ws_module=fake_module,
    )

    assert client.send(str(image)) is True
    assert client._reader_thread is not None
    assert client._reader_thread.is_alive()

    # Wait briefly for the reader thread to send a ping
    import time
    time.sleep(0.12)
    assert len(pings) >= 1

    client.close()
    assert client._stop_reader.is_set()


def test_persistent_websocket_client_handles_push_risk_score(monkeypatch):
    updated_scores = []
    monkeypatch.setattr(main, "update_risk_led", lambda s: updated_scores.append(s))

    client = main.PersistentWebSocketClient(url="ws://localhost:9999/ws")

    # Valid risk_score payload
    client._handle_incoming_message(json.dumps({"type": "risk_score", "risk_score": 80}))
    assert updated_scores == [80.0]

    # Valid risk_update with score key
    client._handle_incoming_message(json.dumps({"type": "risk_update", "score": 45.5}))
    assert updated_scores == [80.0, 45.5]

    # Malformed or non-risk messages are handled gracefully without raising
    client._handle_incoming_message("not-json")
    client._handle_incoming_message(json.dumps({"type": "unrelated", "data": 123}))
    client._handle_incoming_message(json.dumps({"type": "risk_score", "score": "invalid"}))
    assert len(updated_scores) == 2


def test_http_session_reused_in_main():
    import requests
    assert isinstance(main._http_session, requests.Session)


def test_close_ws_client():
    client = main.PersistentWebSocketClient(url="ws://localhost:9999/ws")
    main._ws_client = client
    assert main._ws_client is not None

    main.close_ws_client()
    assert main._ws_client is None
    assert client._stop_reader.is_set()


def test_sensor_loop_posts_measured_wifi_signal_strength(monkeypatch):
    from unittest.mock import MagicMock

    posted_payloads = []
    main.stop_event.clear()

    monkeypatch.setattr(main, "get_water_level", lambda: 35.0)
    monkeypatch.setattr(main.water_level_filter, "process", lambda lvl: (lvl, "accepted"))
    monkeypatch.setattr(main, "get_wifi_signal_strength", lambda: -58)
    monkeypatch.setattr(main, "SENSOR_POST_ENABLED", True)
    monkeypatch.setattr(main, "SENSOR_INTERVAL", 0.01)

    class DummyResponse:
        status_code = 200

        def raise_for_status(self):
            pass

    def fake_post(url, json=None, headers=None, timeout=None):
        posted_payloads.append(json)
        main.stop_event.set()
        return DummyResponse()

    monkeypatch.setattr(main._http_session, "post", fake_post)

    try:
        main.sensor_loop()
    finally:
        main.stop_event.set()

    assert len(posted_payloads) == 1
    assert posted_payloads[0]["raw_distance_cm"] == 35.0
    assert posted_payloads[0]["signal_strength"] == -58












