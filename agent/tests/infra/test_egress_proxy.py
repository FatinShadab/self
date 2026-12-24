"""The hardened profile's proxy must serve parallel requests and wait for slow model replies."""
from __future__ import annotations

import importlib.util
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

PROXY = next(
    (p for p in (Path(__file__).resolve().parents[3] / "scripts" / "egress_proxy.py",
                 Path("/opt/scripts/egress_proxy.py")) if p.is_file()), None)


@unittest.skipIf(PROXY is None, "egress_proxy.py is not in this image")
class EgressProxyTests(unittest.TestCase):
    def setUp(self) -> None:
        spec = importlib.util.spec_from_file_location("egress_proxy_under_test", PROXY)
        self.module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.module)

    def start_proxy(self, allowlist: Path) -> tuple[str, int]:
        with socket.create_server(("127.0.0.1", 0)) as free:
            address = free.getsockname()
        threading.Thread(target=self.module.run_proxy, args=(address[1], allowlist), daemon=True).start()
        for _ in range(100):
            try:
                socket.create_connection(address, timeout=1).close()
                return address
            except OSError:
                time.sleep(0.05)
        self.fail("proxy did not start")

    def test_plain_request_asks_upstream_to_close(self) -> None:
        """The proxy relays one reply per connection, so it must not promise to keep it open."""
        upstream = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(upstream.close)
        seen: list[bytes] = []

        def answer() -> None:
            conn, _ = upstream.accept()
            with conn:
                seen.append(conn.recv(4096))
                while b"\r\n\r\n" not in seen[0]:
                    seen[0] += conn.recv(4096)
                conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi")

        threading.Thread(target=answer, daemon=True).start()
        with tempfile.TemporaryDirectory() as temp:
            allowlist = Path(temp) / "allow.txt"
            allowlist.write_text("127.0.0.1\n", encoding="utf-8")
            client = socket.create_connection(self.start_proxy(allowlist), timeout=5)
            self.addCleanup(client.close)
            url = f"http://127.0.0.1:{upstream.getsockname()[1]}/x"
            client.sendall(f"GET {url} HTTP/1.1\r\nHost: h\r\nConnection: keep-alive\r\n\r\n".encode())
            reply = b""
            while chunk := client.recv(4096):
                reply += chunk
        self.assertTrue(reply.endswith(b"hi"))
        self.assertIn(b"connection: close", seen[0].lower())
        self.assertNotIn(b"keep-alive", seen[0].lower())

    def test_open_tunnel_does_not_block_a_second_client(self) -> None:
        upstream = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(upstream.close)
        with tempfile.TemporaryDirectory() as temp:
            allowlist = Path(temp) / "allow.txt"
            allowlist.write_text("127.0.0.1\n", encoding="utf-8")
            address = self.start_proxy(allowlist)
            request = f"CONNECT 127.0.0.1:{upstream.getsockname()[1]} HTTP/1.1\r\n\r\n".encode()
            for _ in range(2):
                client = socket.create_connection(address, timeout=5)
                self.addCleanup(client.close)
                client.sendall(request)
                self.assertIn(b"200", client.recv(200))  # the first tunnel is still open

    def test_idle_limit_exceeds_the_model_client_timeout(self) -> None:
        self.assertGreater(self.module.IDLE_SECONDS, 120)

    def test_shipped_allowlist_covers_the_default_provider(self) -> None:
        for path in (Path(__file__).resolve().parents[3] / "config" / "egress_allowlist.txt",
                     Path("/opt/config/egress_allowlist.txt")):
            if path.is_file():
                self.assertTrue(self.module.Allowlist(path).is_allowed("ollama.com"))
                return
        self.skipTest("config is not mounted")


if __name__ == "__main__":
    unittest.main()
