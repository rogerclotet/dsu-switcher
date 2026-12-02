"""Serialized settings, session selection and proxy lifecycle."""

import asyncio
import time
from dataclasses import replace
from pathlib import Path
from uuid import uuid4

from . import protocol
from .migration import Migration
from .proxy import Proxy
from .settings import LISTENER, MAX_SOURCES, Settings, Source, UserError, atomic_json, read_json, resolve


class Session:
    def __init__(self, path: Path, service, *, proxy=None):
        self.path = path
        self.proxy = proxy if proxy is not None else Proxy()
        self.migration = Migration(path.with_name("migration.json"), service)
        self.settings = Settings()
        self.active = None
        self.health = {}
        self.last_probe = float("-inf")
        self.config_error = None
        self.listener_error = None
        self.lock = asyncio.Lock()

    async def initialize(self):
        async with self.lock:
            try:
                self.settings = Settings.parse(read_json(self.path))
            except FileNotFoundError:
                pass
            except (UserError, OSError, ValueError) as error:
                self.config_error = f"Cannot read settings at {self.path}. {error} See README to recover the file."
            self.active = self.settings.default_source
            self.migration.load()
            if self.config_error or self.migration.error:
                return
            try:
                await self.migration.recover(self)
                if self.settings.enabled:
                    await self.apply(self.settings, self.active, start=True)
            except (UserError, OSError) as error:
                self.listener_error = str(error)

    def state(self):
        return {
            "settings": self.settings.json(),
            "active": self.active,
            "listening": self.proxy.running,
            "upstream": self.proxy.upstream,
            "last_response": self.proxy.last_response,
            "health": self.health.copy(),
            "error": self.config_error or self.listener_error,
            "settings_error": self.config_error is not None,
            "service_error": self.migration.error,
            "service_busy": self.migration.busy,
            "can_restore": self.migration.transaction is not None,
        }

    def persist(self, settings, *, force=False):
        if force or settings != self.settings:
            atomic_json(self.path, settings.json())
            self.settings = settings

    async def apply(self, settings, active, *, endpoint=None, start=False):
        before = self.proxy.upstream
        if settings.enabled and (self.proxy.running or start):
            source = settings.source(active)
            same_selection = self.active == active and any(
                saved.id == active and (saved.host, saved.port) == (source.host, source.port)
                for saved in self.settings.sources
            )
            if endpoint is None:
                endpoint = before if before and same_selection else await resolve(source, self.proxy.listener)
            self.proxy.start(endpoint)
            try:
                self.persist(settings)
            except OSError:
                if before is None:
                    self.proxy.stop()
                elif self.proxy.upstream != before:
                    try:
                        self.proxy.switch(before)
                    except UserError as error:
                        self.proxy.stop()
                        self.listener_error = str(error)
                raise
            self.listener_error = None
        else:
            self.persist(settings)
            if not settings.enabled:
                self.proxy.stop()
                self.listener_error = None
        self.active = active

    def _require_settings(self, *, allow_recovery=False):
        if self.config_error:
            raise UserError(self.config_error)
        if self.migration.error and not allow_recovery:
            raise UserError(self.migration.error)

    async def set_enabled(self, enabled):
        async with self.lock:
            self._require_settings()
            if type(enabled) is not bool:
                raise UserError("Invalid forwarding setting.")
            if enabled and self.settings.default_source is None:
                raise UserError("Set a startup default before enabling forwarding.")
            active = self.active or self.settings.default_source
            await self.apply(replace(self.settings, enabled=enabled), active, start=enabled)

    async def select_source(self, identity):
        async with self.lock:
            self._require_settings()
            source = self.settings.source(identity)
            endpoint = await resolve(source, self.proxy.listener)
            await self.apply(self.settings, identity, endpoint=endpoint, start=self.settings.enabled)

    async def set_default(self, identity):
        async with self.lock:
            self._require_settings()
            source = self.settings.source(identity)
            await resolve(source, self.proxy.listener)
            self.persist(replace(self.settings, default_source=identity))
            if self.active is None:
                self.active = identity

    async def save_source(self, identity, name, host, port):
        async with self.lock:
            self._require_settings()
            previous = None
            if identity is not None:
                previous = self.settings.source(identity)
            elif len(self.settings.sources) >= MAX_SOURCES:
                raise UserError(f"DSU Switcher supports up to {MAX_SOURCES} sources.")
            source = Source.parse({"id": identity if previous else uuid4().hex,
                                   "name": name, "host": host, "port": port})
            if previous is None:
                sources = (*self.settings.sources, source)
            else:
                sources = tuple(source if item.id == identity else item for item in self.settings.sources)
            settings = replace(self.settings, sources=sources)
            if previous is not None and (previous.host, previous.port) == (source.host, source.port):
                self.persist(settings)
                return

            endpoint = await resolve(source, self.proxy.listener)
            selected_endpoint = endpoint if self.active == source.id else None
            await self.apply(settings, self.active, endpoint=selected_endpoint)
            if previous is not None:
                self.health.pop(source.id, None)

    async def remove_source(self, identity, disable_if_default):
        async with self.lock:
            self._require_settings()
            self.settings.source(identity)
            settings = self.settings
            if identity == settings.default_source:
                if disable_if_default is not True:
                    raise UserError("Choose another startup default, or confirm that forwarding should be disabled.")
                settings = replace(settings, enabled=False, default_source=None)
            active = settings.default_source if self.active == identity else self.active
            sources = tuple(source for source in settings.sources if source.id != identity)
            await self.apply(replace(settings, sources=sources), active)
            self.health.pop(identity, None)

    async def test_source(self, identity):
        async with self.lock:
            self._require_settings()
            source = self.settings.source(identity)
            now = time.monotonic()
            if now - self.last_probe < 1:
                raise UserError("Wait a second before testing another source.")
            self.last_probe = now
            endpoint = self.proxy.upstream if identity == self.active else None
            if endpoint is None:
                endpoint = await resolve(source, self.proxy.listener)
            responding = await protocol.probe(endpoint)
            previous = self.health.get(identity, {})
            self.health[identity] = {
                "responding": responding, "checked_at": time.time(),
                "last_response": time.time() if responding else previous.get("last_response"),
            }

    async def inspect_service(self):
        async with self.lock:
            return await self.migration.inspect(self.settings, self.proxy.running)

    async def migrate(self, token):
        async with self.lock:
            self._require_settings()
            if self.proxy.running:
                raise UserError("The proxy already owns the listener port.")
            self.migration.busy = True
            try:
                await self.migration.move(token, self)
            finally:
                self.migration.busy = False

    async def restore(self):
        async with self.lock:
            self._require_settings(allow_recovery=True)
            self.migration.busy = True
            try:
                await self.migration.restore(self)
                self.listener_error = None
                self.health = {identity: result for identity, result in self.health.items()
                               if any(source.id == identity for source in self.settings.sources)}
            finally:
                self.migration.busy = False

    async def close(self):
        async with self.lock:
            self.proxy.stop()


class UnavailableService:
    def __init__(self, error):
        self.message = str(error)

    def inspect(self):
        raise UserError(self.message)

    def remove(self, _name, _port):
        raise UserError(self.message)
