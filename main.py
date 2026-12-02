"""Decky Loader API v1 entry point."""

import asyncio
from pathlib import Path

import decky

from dsu_switcher.service import SteamDeckService
from dsu_switcher.session import Session, UnavailableService
from dsu_switcher.settings import UserError

RPC_ACTIONS = {
    action.__name__: action for action in (
        Session.set_enabled, Session.select_source, Session.set_default,
        Session.save_source, Session.remove_source, Session.test_source,
        Session.inspect_service, Session.migrate, Session.restore,
    )
}


class Plugin:
    def __init__(self):
        self.ready = asyncio.Event()
        self.session = None

    async def _main(self):
        if self.session is not None:
            return
        try:
            service = SteamDeckService(decky.DECKY_USER, decky.DECKY_USER_HOME)
        except (UserError, KeyError) as error:
            service = UnavailableService(error)
        self.session = Session(Path(decky.DECKY_PLUGIN_SETTINGS_DIR) / "settings.json", service)
        try:
            await self.session.initialize()
        finally:
            self.ready.set()

    async def _unload(self):
        if self.session is not None:
            await self.session.close()

    async def _run(self, action, *arguments):
        await self.ready.wait()
        try:
            if not isinstance(action, str) or action not in RPC_ACTIONS:
                raise UserError("Unknown DSU Switcher action.")
            data = await RPC_ACTIONS[action](self.session, *arguments)
            return {"ok": True, "state": self.session.state(), "data": data}
        except (UserError, OSError) as error:
            return {"ok": False, "state": self.session.state(), "error": str(error)}

    async def get_state(self):
        await self.ready.wait()
        return self.session.state()

    async def set_enabled(self, enabled):
        return await self._run("set_enabled", enabled)

    async def select_source(self, identity):
        return await self._run("select_source", identity)

    async def set_default(self, identity):
        return await self._run("set_default", identity)

    async def save_source(self, identity, name, host, port):
        return await self._run("save_source", identity, name, host, port)

    async def remove_source(self, identity, disable_if_default):
        return await self._run("remove_source", identity, disable_if_default)

    async def test_source(self, identity):
        return await self._run("test_source", identity)

    async def inspect_service(self):
        return await self._run("inspect_service")

    async def migrate_service(self, token):
        return await self._run("migrate", token)

    async def restore_service(self):
        return await self._run("restore")
