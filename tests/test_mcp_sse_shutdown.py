"""Exercise the real SDK with a standalone SSE reader and concurrent session DELETE."""

import logging

import anyio
from mcp.server.streamable_http import GET_STREAM_KEY, StreamableHTTPServerTransport


async def exercise_stream():
    transport = StreamableHTTPServerTransport(mcp_session_id="test-session")
    responses = []

    async def send(message):
        if message["type"] == "http.response.start":
            responses.append(message["status"])

    async def receive():
        await anyio.sleep_forever()

    scope = {
        "type": "http", "path": "/mcp", "method": "GET",
        "headers": [(b"accept", b"text/event-stream"), (b"mcp-session-id", b"test-session")],
    }
    with anyio.fail_after(4):
        async with transport.connect(), anyio.create_task_group() as tasks:
            tasks.start_soon(transport.handle_request, scope, receive, send)
            while GET_STREAM_KEY not in transport._request_streams or not responses:
                await anyio.sleep(0)
            # Reproduce DELETE while the GET reader is blocked, without a timing sleep.
            stream = transport._request_streams[GET_STREAM_KEY][0]
            while not stream.statistics().tasks_waiting_receive:
                await anyio.sleep(0)
            await transport.handle_request(dict(scope, method="DELETE"), receive, send)
    assert responses == [200, 200]
    assert transport.is_terminated
    assert GET_STREAM_KEY not in transport._request_streams


def test_session_delete(caplog):
    with caplog.at_level(logging.DEBUG, logger="mcp.server.streamable_http"):
        anyio.run(exercise_stream)
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]
