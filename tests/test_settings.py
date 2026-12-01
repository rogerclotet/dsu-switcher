import asyncio
import json
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from support import MockDSU, udp

from dsu_switcher.proxy import Proxy
from dsu_switcher.session import Session, UnavailableService
from dsu_switcher.settings import LISTENER, Settings, Source, UserError, atomic_json, read_json, resolve


class SettingsTests(unittest.TestCase):
    def test_default_and_round_trip(self):
        source = Source("deck", "Steam Deck", "localhost", 26762)
        settings = Settings(True, source.id, (source,))
        self.assertEqual(Settings.parse(settings.json()), settings)
        self.assertFalse(Settings().enabled)

    def test_invalid_schemas(self):
        source = {"id": "ok", "name": "Name", "host": "localhost", "port": 30001}
        invalid = (
            {"schema_version": True}, {"listen_port": "26760"}, {"listen_port": 42},
            {"listen_host": "0.0.0.0"}, {"enabled": "true"}, {"enabled": True},
            {"default_source": []}, {"default_source": "missing"}, {"sources": [source, source]},
            {"sources": [source | {"name": "  "}]}, {"sources": [source | {"name": "one\ntwo"}]},
            {"sources": [source | {"id": ""}]}, {"sources": [source | {"port": True}]},
            {"sources": [source | {"port": 65536}]}, {"sources": [source | {"host": "https://example.com"}]},
            {"sources": [source | {"host": "::1"}]},
        )
        for mutation in invalid:
            with self.subTest(mutation=mutation), self.assertRaises(UserError):
                Settings.parse(Settings().json() | mutation)

    def test_atomic_save_retains_previous_file_on_replace_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            atomic_json(path, {"original": True})
            with patch("dsu_switcher.settings.os.replace", side_effect=OSError("disk")):
                with self.assertRaises(OSError):
                    atomic_json(path, {"original": False})
            self.assertEqual(read_json(path), {"original": True})
            self.assertEqual(list(path.parent.iterdir()), [path])


class SessionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "settings.json"
        with udp() as sock:
            self.listener = sock.getsockname()
        self.first = MockDSU(1)
        self.second = MockDSU(2)
        self.addCleanup(self.first.close)
        self.addCleanup(self.second.close)
        self.session = self.create_session()
        await self.session.initialize()

    def create_session(self):
        session = Session(self.path, UnavailableService("mock"),
                          proxy=Proxy(self.listener))
        self.addAsyncCleanup(session.close)
        return session

    async def add(self, name, server):
        await self.session.save_source(None, name, server.endpoint[0], server.endpoint[1])
        return self.session.settings.sources[-1].id

    async def test_session_selection_reverts_to_startup_default_after_reload(self):
        first, second = await self.add("Deck", self.first), await self.add("Controller", self.second)
        await self.session.set_default(first)
        await self.session.set_enabled(True)
        await self.session.select_source(second)
        self.assertEqual(self.session.active, second)
        self.assertEqual(self.session.proxy.upstream, self.second.endpoint)
        self.assertEqual(read_json(self.path)["default_source"], first)
        await self.session.close()
        restarted = self.create_session()
        await restarted.initialize()
        self.assertEqual(restarted.active, first)
        self.assertEqual(restarted.proxy.upstream, self.first.endpoint)

    async def test_edit_active_and_delete_fallback(self):
        first, second = await self.add("Deck", self.first), await self.add("Controller", self.second)
        await self.session.set_default(first)
        await self.session.set_enabled(True)
        await self.session.select_source(second)
        await self.session.save_source(second, "Gamepad", *self.first.endpoint)
        self.assertEqual(self.session.proxy.upstream, self.first.endpoint)
        await self.session.remove_source(second, False)
        self.assertEqual(self.session.active, first)
        with self.assertRaisesRegex(UserError, "another startup default"):
            await self.session.remove_source(first, False)
        await self.session.remove_source(first, True)
        self.assertFalse(self.session.settings.enabled)
        self.assertIsNone(self.session.active)
        self.assertFalse(self.session.proxy.running)

    async def test_rename_active_source_without_resolving_its_host(self):
        host, port = "controller.local", self.first.endpoint[1]
        loop = asyncio.get_running_loop()
        records = [(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP, "", self.first.endpoint)]
        with patch.object(loop, "getaddrinfo", return_value=records):
            await self.session.save_source(None, "Controller", host, port)
            source, = self.session.settings.sources
            await self.session.set_default(source.id)
            await self.session.set_enabled(True)
        listener = self.session.proxy.sock

        with patch.object(loop, "getaddrinfo", side_effect=socket.gaierror("Hostname unavailable")) as lookup:
            await self.session.save_source(source.id, "Living room controller", host, port)
            lookup.assert_not_awaited()

        saved = Settings.parse(read_json(self.path)).source(source.id)
        self.assertEqual(saved, Source(source.id, "Living room controller", host, port))
        self.assertEqual(self.session.active, source.id)
        self.assertIs(self.session.proxy.sock, listener)
        self.assertEqual(self.session.proxy.upstream, self.first.endpoint)

    async def test_listener_conflict_preserves_settings(self):
        first = await self.add("Deck", self.first)
        await self.session.set_default(first)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind(self.listener)
            with self.assertRaisesRegex(UserError, "already in use"):
                await self.session.set_enabled(True)
        self.assertFalse(read_json(self.path)["enabled"])
        self.assertFalse(self.session.proxy.running)

    async def test_source_probe_is_isolated_and_rate_limited(self):
        source = await self.add("Deck", self.first)
        await self.session.test_source(source)
        self.assertTrue(self.session.state()["health"][source]["responding"])
        self.assertIsNotNone(self.session.state()["health"][source]["last_response"])
        self.assertFalse(self.session.proxy.running)
        with self.assertRaisesRegex(UserError, "Wait a second"):
            await self.session.test_source(source)

    async def test_proxy_rolls_back_after_persistence_failure(self):
        source = await self.add("Deck", self.first)
        await self.session.set_default(source)
        with patch("dsu_switcher.session.atomic_json", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                await self.session.set_enabled(True)
        self.assertFalse(self.session.proxy.running)
        self.assertFalse(read_json(self.path)["enabled"])

    async def test_corrupt_config_survives_startup_and_edit_attempt(self):
        self.path.write_text("invalid json", encoding="utf-8")
        session = self.create_session()
        await session.initialize()
        self.assertIn("Cannot read settings", session.state()["error"])
        with self.assertRaisesRegex(UserError, "Cannot read settings"):
            await session.save_source(None, "Controller", *self.first.endpoint)
        self.assertEqual(self.path.read_text(), "invalid json")
        self.assertFalse(session.proxy.running)

    async def test_rejects_loop_aliases_and_wildcard(self):
        for host in ("127.0.0.1", "localhost", "127.1", "127.0.0.2"):
            with self.subTest(host=host), self.assertRaisesRegex(UserError, "points back"):
                await resolve(Source("loop", "Loop", host, LISTENER[1]))
        with self.assertRaisesRegex(UserError, "not a unicast"):
            await resolve(Source("wild", "Wildcard", "0.0.0.0", 26761))
        self.assertEqual(await resolve(Source("local", "Local", "localhost", 26761)),
                         ("127.0.0.1", 26761))

    async def test_rejects_hostname_with_any_local_alias_at_listener_port(self):
        records = [
            (socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP, "", ("192.0.2.10", LISTENER[1])),
            (socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP, "", LISTENER),
        ]
        with patch.object(asyncio.get_running_loop(), "getaddrinfo", return_value=records):
            with self.assertRaisesRegex(UserError, "points back"):
                await resolve(Source("mixed", "Mixed", "dsu.example", LISTENER[1]))
