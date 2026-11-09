import asyncio
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

from database_proxy import connection, effective_delay


class DelayLeaseTests(unittest.TestCase):
    def test_active_expired_and_invalid_policy(self):
        with tempfile.TemporaryDirectory() as directory:
            policy = Path(directory) / "policy.json"
            with patch("database_proxy.POLICY_PATH", policy), patch("database_proxy.time.time", return_value=100):
                self.assertEqual(effective_delay(.02), .02)
                policy.write_text(json.dumps({"delay_ms": 200, "expires_unix": 120}))
                self.assertEqual(effective_delay(.02), .2)
                for value in ({"delay_ms": 200, "expires_unix": 99},
                              {"delay_ms": 2000, "expires_unix": 120},
                              {"delay_ms": "NaN", "expires_unix": 120}, None):
                    policy.write_text(json.dumps(value))
                    self.assertEqual(effective_delay(.02), .02)
                policy.write_text("partial-write")
                self.assertEqual(effective_delay(.02), .02)


class DatabaseProxyTests(unittest.IsolatedAsyncioTestCase):
    async def test_bidirectional_binary_stream_survives_multiple_requests(self):
        async def echo(reader, writer):
            try:
                while data := await reader.read(65536):
                    writer.write(data)
                    await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        backend = await asyncio.start_server(echo, "127.0.0.1", 0)
        port = backend.sockets[0].getsockname()[1]
        proxy = await asyncio.start_server(lambda r, w: connection(r, w, "127.0.0.1", port, .02), "127.0.0.1", 0)
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", proxy.sockets[0].getsockname()[1])
            for payload in (b"\x00\xffdatabase-request", b"another-message\x00"):
                started = time.monotonic()
                writer.write(payload)
                await writer.drain()
                self.assertEqual(await asyncio.wait_for(reader.readexactly(len(payload)), 2), payload)
                self.assertGreaterEqual(time.monotonic() - started, .015)
            writer.write_eof()
            self.assertEqual(await asyncio.wait_for(reader.read(), 2), b"")
            writer.close()
            await writer.wait_closed()
        finally:
            proxy.close()
            backend.close()
            await proxy.wait_closed()
            await backend.wait_closed()
