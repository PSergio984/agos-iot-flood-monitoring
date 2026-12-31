import asyncio
from types import SimpleNamespace

import pytest
from websockets.asyncio.server import serve

import main
import ws_sender


class StopLoop(Exception):
    pass


async def _connect_through_redirect(connect):
    """Run connect(url) against a redirecting server; return the keys each server received."""
    redirect_keys = []
    target_keys = []

    def _on_target(connection, request):
        target_keys.append(request.headers.get("x-api-key"))

    async def _handler(ws):
        await ws.wait_closed()

    async with serve(_handler, "127.0.0.1", 0, process_request=_on_target) as target:
        target_port = target.sockets[0].getsockname()[1]

        def _redirect(connection, request):
            redirect_keys.append(request.headers.get("x-api-key"))
            response = connection.respond(302, "")
            response.headers["Location"] = f"ws://127.0.0.1:{target_port}/"
            return response

        async with serve(_handler, "127.0.0.1", 0, process_request=_redirect) as origin:
            await connect(f"ws://127.0.0.1:{origin.sockets[0].getsockname()[1]}/ws/rpi")
    return redirect_keys, target_keys


def test_main_client_treats_redirect_as_refusal(monkeypatch, tmp_path, caplog):
    image = tmp_path / "img.jpg"
    image.write_bytes(b"jpeg-bytes")
    monkeypatch.setattr(main, "IOT_API_KEY", "dummy-key")

    async def _connect(url):
        client = main.PersistentWebSocketClient(url=url)
        assert await asyncio.to_thread(client.send, str(image)) is False
        # Still waiting after the refusal, so this makes no second request
        assert await asyncio.to_thread(client.send, str(image)) is False
        await asyncio.to_thread(client.close)

    assert asyncio.run(_connect_through_redirect(_connect)) == (["dummy-key"], [])
    assert "[WS] Connection refused (" in caplog.text


def test_ws_sender_does_not_follow_redirect(monkeypatch):
    async def _stop(_delay):
        raise StopLoop

    monkeypatch.setattr(ws_sender, "IOT_API_KEY", "dummy-key")
    monkeypatch.setattr(ws_sender, "asyncio", SimpleNamespace(sleep=_stop))

    async def _connect(url):
        monkeypatch.setattr(ws_sender, "WEBSOCKET_SERVER_URL", url)
        with pytest.raises(StopLoop):
            await asyncio.wait_for(ws_sender.run(), 5)

    assert asyncio.run(_connect_through_redirect(_connect)) == (["dummy-key"], [])
