import importlib.util
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

from support import MockDSU, udp

from dsu_switcher.proxy import Proxy
from dsu_switcher.session import Session


class DeckyEntrypointTests(unittest.IsolatedAsyncioTestCase):
    async def test_rpc_and_unload_through_api_v1_entrypoint(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        decky = types.SimpleNamespace(
            DECKY_USER="", DECKY_USER_HOME="", DECKY_PLUGIN_SETTINGS_DIR=directory.name,
        )
        with udp() as sock:
            address = sock.getsockname()
        server = MockDSU(1)
        self.addCleanup(server.close)
        entrypoint = Path(__file__).resolve().parents[1] / "main.py"
        spec = importlib.util.spec_from_file_location("test_decky_plugin", entrypoint)
        module = importlib.util.module_from_spec(spec)
        # Match Decky's import of main.py with its API module and py_modules available.
        with patch.dict(sys.modules, {"decky": decky}):
            spec.loader.exec_module(module)
        with patch.object(module, "Session", side_effect=lambda path, service:
                          Session(path, service, proxy=Proxy(address))):
            plugin = module.Plugin()
            self.addAsyncCleanup(plugin._unload)
            await plugin._main()
        self.assertFalse((await plugin.get_state())["listening"])
        invalid = await plugin.set_enabled(True)
        self.assertFalse(invalid["ok"])
        self.assertIn("startup default", invalid["error"])
        added = await plugin.save_source(None, "Deck", *server.endpoint)
        self.assertTrue(added["ok"])
        identity = added["state"]["settings"]["sources"][0]["id"]
        self.assertTrue((await plugin.set_default(identity))["ok"])
        enabled = await plugin.set_enabled(True)
        self.assertTrue(enabled["ok"])
        self.assertTrue(enabled["state"]["listening"])
        self.assertEqual(enabled["state"]["active"], identity)
        await plugin._unload()
        self.assertFalse((await plugin.get_state())["listening"])
