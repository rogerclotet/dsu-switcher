"""Journaled, reversible operations on SteamDeckGyroDSU."""

import asyncio
import time
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import uuid4

from . import protocol
from .service import DROP_IN, UNIT, alternate_port, port_free
from .settings import LISTENER, MAX_SOURCES, Settings, Source, UserError, atomic_json, parse_port, read_json, sync_directory


@dataclass(frozen=True)
class Transaction:
    phase: str
    name: str
    port: int
    original: Settings

    @property
    def source(self):
        return Source(self.name.removeprefix("90-dsu-switcher-").removesuffix(".conf"),
                      "Steam Deck", LISTENER[0], self.port)

    @classmethod
    def parse(cls, raw):
        if (
            not isinstance(raw, dict)
            or raw.get("phase") not in ("moving", "migrated", "restoring")
            or not isinstance(raw.get("name"), str)
            or not DROP_IN.fullmatch(raw["name"])
        ):
            raise UserError("Invalid SteamDeckGyroDSU migration journal.")
        port = parse_port(raw.get("port"))
        if not 26762 <= port < 26862:
            raise UserError("The journal has an invalid alternate port.")
        return cls(raw["phase"], raw["name"], port, Settings.parse(raw.get("original")))

    def json(self):
        return {"phase": self.phase, "name": self.name, "port": self.port, "original": self.original.json()}


class Migration:
    def __init__(self, path: Path, service, *, probe=protocol.probe, check_port=port_free,
                 find_port=alternate_port, timeout=8):
        self.path = path
        self.service = service
        self.probe = probe
        self.check_port = check_port
        self.find_port = find_port
        self.timeout = timeout
        self.transaction = None
        self.proposal = None
        self.error = None
        self.busy = False

    def load(self):
        try:
            self.transaction = Transaction.parse(read_json(self.path))
        except FileNotFoundError:
            pass
        except (UserError, OSError, ValueError) as error:
            self.error = f"Cannot read the migration journal at {self.path}. {error} See README recovery."
        return self.transaction

    def _save(self, transaction):
        atomic_json(self.path, transaction.json())
        self.transaction = transaction

    def _finish(self):
        self.path.unlink(missing_ok=True)
        sync_directory(self.path.parent)
        self.transaction = None
        self.error = None

    async def inspect(self, settings, listener_running):
        self.proposal = None
        if self.error:
            return {"kind": "recovery", "message": self.error}
        if self.transaction is not None:
            if self.transaction.phase != "migrated":
                return {"kind": "recovery", "message": "A service transaction needs recovery."}
            return {"kind": "migrated", "port": self.transaction.port, "unit": UNIT}
        if listener_running or await asyncio.to_thread(self.check_port, LISTENER):
            return {"kind": "free"}
        try:
            if not await asyncio.to_thread(self.service.inspect):
                return {"kind": "free"}
            if len(settings.sources) >= MAX_SOURCES:
                raise UserError("Remove a DSU source before registering SteamDeckGyroDSU.")
            excluded = {LISTENER[1], *(source.port for source in settings.sources)}
            port = await asyncio.to_thread(self.find_port, excluded)
        except (UserError, OSError) as error:
            return {"kind": "manual", "message": str(error)}
        token = uuid4().hex
        self.proposal = (token, port, time.monotonic() + 120, settings)
        return {"kind": "confirm", "unit": UNIT, "old_port": LISTENER[1], "port": port, "token": token,
                "sets_default": settings.default_source is None}

    async def _verified_response(self, port):
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout
        error = None
        while (remaining := deadline - loop.time()) > 0:
            try:
                await asyncio.to_thread(self.service.verify_owner, port)
                remaining = deadline - loop.time()
                if remaining > 0 and await self.probe((LISTENER[0], port), min(remaining, 0.6)):
                    return
            except UserError as problem:
                error = problem
            await asyncio.sleep(min(0.2, max(0, deadline - loop.time())))
        raise UserError(f"{UNIT} did not provide a verified DSU response on UDP {port}. {error or ''}".strip())

    async def _restore_service(self, transaction):
        await asyncio.to_thread(self.service.remove, transaction.name, transaction.port)
        await asyncio.to_thread(self.service.restart)
        await self._verified_response(LISTENER[1])

    async def move(self, token, session):
        proposal, self.proposal = self.proposal, None
        if self.transaction or self.error or proposal is None or token != proposal[0] or time.monotonic() >= proposal[2]:
            raise UserError("The migration proposal expired. Inspect the port again.")
        _, port, _, inspected_settings = proposal
        if session.settings != inspected_settings:
            raise UserError("Source settings changed after inspection. Inspect again.")
        if not await asyncio.to_thread(self.service.inspect):
            raise UserError("The service no longer owns the listener port. Inspect again.")
        if not await asyncio.to_thread(self.check_port, ("0.0.0.0", port)):
            raise UserError(f"UDP {port} is already in use. Inspect again to choose a different port.")
        transaction = Transaction("moving", f"90-dsu-switcher-{token}.conf", port, session.settings)
        self._save(transaction)
        try:
            await asyncio.to_thread(self.service.install, transaction.name, port)
            await asyncio.to_thread(self.service.restart)
            await self._verified_response(port)
            source = transaction.source
            settings = replace(session.settings, enabled=True,
                               default_source=session.settings.default_source or source.id,
                               sources=(*session.settings.sources, source))
            # The actual exclusive proxy bind verifies that UDP 26760 was released.
            await session.apply(settings, source.id, endpoint=(source.host, source.port), start=True)
            self._save(replace(transaction, phase="migrated"))
        except (UserError, OSError) as error:
            try:
                await self.recover(session)
            except (UserError, OSError) as rollback_error:
                raise UserError(f"Migration failed. {error} Rollback could not be verified. {rollback_error}") from error
            raise UserError(f"Migration failed. {error} The original service was restored.") from error

    def _disabled_settings(self, session, transaction):
        generated = transaction.source
        sources = tuple(source for source in session.settings.sources if source != generated)
        default = session.settings.default_source
        if not any(source.id == default for source in sources):
            default = None
        return replace(session.settings, enabled=False, sources=sources, default_source=default)

    async def recover(self, session):
        transaction = self.transaction
        if transaction is None or transaction.phase == "migrated":
            return
        session.proxy.stop()
        try:
            if transaction.phase == "restoring":
                session.persist(self._disabled_settings(session, transaction))
                session.active = session.settings.default_source
            await self._restore_service(transaction)
            if transaction.phase == "moving":
                # The failed settings write may have replaced the file before raising.
                session.persist(transaction.original, force=True)
                session.active = transaction.original.default_source
            self._finish()
        except (UserError, OSError) as error:
            self.error = f"Recovery incomplete. {error} See README before uninstalling."
            raise UserError(self.error) from error

    async def restore(self, session):
        transaction = self.transaction
        if transaction is None:
            raise UserError(self.error or "There is no recorded SteamDeckGyroDSU migration.")
        if transaction.phase == "migrated":
            self._save(replace(transaction, phase="restoring"))
        elif transaction.phase == "moving" and transaction.original.enabled:
            self._save(replace(transaction, original=replace(transaction.original, enabled=False)))
        await self.recover(session)
