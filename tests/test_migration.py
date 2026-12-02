import os
import socket
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from support import udp

from dsu_switcher.migration import Migration, Transaction
from dsu_switcher.service import UNIT, SteamDeckService, drop_in_contents
from dsu_switcher.session import Session
from dsu_switcher.settings import LISTENER, Settings, UserError, atomic_json, read_json

ALTERNATE = 26762
NAME = f"90-dsu-switcher-{'a' * 32}.conf"


class FakeService:
    def __init__(self):
        self.port = LISTENER[1]
        self.override = None
        self.external_edit = False
        self.identifiable = True
        self.fail_restarts = 0
        self.restarts = 0
        self.probe_failure = None
        self.bind_race = False

    def inspect(self):
        if not self.identifiable:
            raise UserError("Could not prove ownership. Use manual setup.")
        return self.port == LISTENER[1]

    def install(self, name, port):
        if self.override is not None:
            raise UserError("Override already exists.")
        self.override = (name, port)

    def verify_owner(self, port):
        if self.port != port:
            raise UserError("Wrong service owner.")

    def remove(self, name, port):
        if self.external_edit or self.override not in (None, (name, port)):
            raise UserError("The override was edited.")
        self.override = None

    def restart(self):
        self.restarts += 1
        if self.fail_restarts:
            self.fail_restarts -= 1
            raise UserError("Restart failed.")
        self.port = self.override[1] if self.override else LISTENER[1]

    async def probe(self, endpoint, timeout):
        return endpoint[1] == self.port and self.port != self.probe_failure

    def port_free(self, endpoint):
        return endpoint[1] != self.port


class FakeProxy:
    listener = LISTENER
    last_response = None

    def __init__(self, service):
        self.upstream = None
        self.service = service

    @property
    def running(self):
        return self.upstream is not None

    def start(self, endpoint):
        if self.service.bind_race or not self.service.port_free(LISTENER):
            raise UserError("Listener is already in use.")
        self.upstream = endpoint

    def stop(self):
        self.upstream = None


class MigrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "settings.json"
        self.journal = self.path.with_name("migration.json")
        self.service = FakeService()
        self.session = await self.open_session()

    async def open_session(self):
        session = Session(self.path, self.service, proxy=FakeProxy(self.service))
        session.migration = Migration(
            self.journal, self.service, probe=self.service.probe, check_port=self.service.port_free,
            find_port=lambda excluded: next(port for port in range(ALTERNATE, ALTERNATE + 3)
                                            if port not in excluded),
            timeout=0.025,
        )
        self.addAsyncCleanup(session.close)
        await session.initialize()
        return session

    async def move(self):
        proposal = await self.session.inspect_service()
        self.assertEqual(proposal["kind"], "confirm")
        await self.session.migrate(proposal["token"])
        return proposal

    async def test_free_port_does_not_inspect_or_restart_service(self):
        self.service.port = ALTERNATE
        with patch.object(self.service, "inspect", side_effect=AssertionError):
            self.assertEqual(await self.session.inspect_service(), {"kind": "free"})
        self.assertEqual(self.service.restarts, 0)
        self.assertFalse(self.journal.exists())

    async def test_unknown_port_owner_is_left_alone(self):
        self.service.identifiable = False
        result = await self.session.inspect_service()
        self.assertEqual(result["kind"], "manual")
        self.assertIn("manual setup", result["message"])
        self.assertIsNone(self.service.override)
        self.assertEqual(self.service.restarts, 0)

    async def test_success_and_restoration(self):
        proposal = await self.move()
        self.assertTrue(proposal["sets_default"])
        source, = self.session.settings.sources
        self.assertEqual((source.name, source.host, source.port), ("Steam Deck", LISTENER[0], ALTERNATE))
        self.assertEqual(self.session.active, source.id)
        self.assertEqual(self.session.settings.default_source, source.id)
        self.assertEqual(self.session.proxy.upstream, (LISTENER[0], ALTERNATE))
        journal = read_json(self.journal)
        self.assertEqual(journal["phase"], "migrated")
        self.assertEqual(self.service.override, (journal["name"], ALTERNATE))

        await self.session.set_enabled(False)
        self.assertFalse(self.session.proxy.running)
        self.assertEqual(self.service.port, ALTERNATE)
        self.assertTrue(self.journal.exists())

        await self.session.restore()
        self.assertEqual(self.service.restarts, 2)
        self.assertEqual(self.service.port, LISTENER[1])
        self.assertIsNone(self.service.override)
        self.assertEqual(self.session.settings, Settings())
        self.assertFalse(self.journal.exists())

    async def test_preserves_other_sources_default_and_user_edits(self):
        await self.session.save_source(None, "Controller", LISTENER[0], ALTERNATE)
        controller, = self.session.settings.sources
        await self.session.set_default(controller.id)
        proposal = await self.move()
        self.assertFalse(proposal["sets_default"])
        self.assertEqual(proposal["port"], ALTERNATE + 1)
        deck = self.session.settings.source(self.session.active)
        self.assertEqual(self.session.settings.default_source, controller.id)
        await self.session.save_source(deck.id, "Renamed Deck", deck.host, deck.port)
        await self.session.restore()
        self.assertFalse(self.session.settings.enabled)
        self.assertEqual(self.session.settings.default_source, controller.id)
        self.assertEqual(self.session.settings.source(controller.id), controller)
        self.assertEqual(self.session.settings.source(deck.id).name, "Renamed Deck")

    async def test_declined_expired_or_stale_proposal_has_no_side_effects(self):
        proposal = await self.session.inspect_service()
        self.assertEqual(self.service.restarts, 0)
        self.assertFalse(self.journal.exists())
        with self.assertRaisesRegex(UserError, "proposal expired"):
            await self.session.migrate("wrong")
        with self.assertRaisesRegex(UserError, "proposal expired"):
            await self.session.migrate(proposal["token"])
        proposal = await self.session.inspect_service()
        self.service.identifiable = False
        with self.assertRaisesRegex(UserError, "Could not prove ownership"):
            await self.session.migrate(proposal["token"])
        self.assertEqual(self.service.restarts, 0)
        self.assertIsNone(self.service.override)

    async def test_restart_failure_rolls_back(self):
        self.service.fail_restarts = 1
        with self.assertRaisesRegex(UserError, "original service was restored"):
            await self.move()
        self.assertEqual(self.service.port, LISTENER[1])
        self.assertIsNone(self.service.override)
        self.assertFalse(self.journal.exists())
        self.assertFalse(self.session.proxy.running)

    async def test_failed_probe_rolls_back(self):
        self.service.probe_failure = ALTERNATE
        with self.assertRaisesRegex(UserError, "did not provide a verified DSU response"):
            await self.move()
        self.assertEqual(self.service.port, LISTENER[1])
        self.assertEqual(self.session.settings, Settings())
        self.assertFalse(self.journal.exists())

    async def test_alternate_port_race_aborts_before_modification(self):
        proposal = await self.session.inspect_service()
        self.session.migration.check_port = lambda endpoint: False
        with self.assertRaisesRegex(UserError, "already in use"):
            await self.session.migrate(proposal["token"])
        self.assertEqual(self.service.restarts, 0)
        self.assertFalse(self.journal.exists())

    async def test_listener_bind_race_after_restart_rolls_back(self):
        self.service.bind_race = True
        with self.assertRaisesRegex(UserError, "Listener is already in use"):
            await self.move()
        self.assertIsNone(self.service.override)
        self.assertEqual(self.service.port, LISTENER[1])
        self.assertFalse(self.journal.exists())
        self.assertEqual(self.session.settings, Settings())

    async def test_rollback_rewrites_settings_after_a_post_rename_sync_failure(self):
        def write_settings(path, data):
            if not data["enabled"]:
                atomic_json(path, data)
                return
            with patch("dsu_switcher.settings.sync_directory", side_effect=OSError("Directory sync failed")):
                atomic_json(path, data)

        with patch("dsu_switcher.session.atomic_json", side_effect=write_settings):
            with self.assertRaisesRegex(UserError, "The original service was restored"):
                await self.move()

        self.assertEqual(self.service.port, LISTENER[1])
        self.assertEqual(Settings.parse(read_json(self.path)), Settings())
        self.assertFalse(self.journal.exists())
        restarted = await self.open_session()
        self.assertFalse(restarted.proxy.running)
        self.assertIsNone(restarted.listener_error)

    async def test_rollback_failure_retains_the_journal_and_can_be_retried(self):
        self.service.fail_restarts = 2
        with self.assertRaisesRegex(UserError, "Rollback could not be verified"):
            await self.move()
        self.assertEqual(read_json(self.journal)["phase"], "moving")
        self.assertIn("Recovery incomplete", self.session.state()["service_error"])
        self.assertFalse(self.session.proxy.running)
        with self.assertRaisesRegex(UserError, "Recovery incomplete"):
            await self.session.set_enabled(False)
        await self.session.restore()
        self.assertFalse(self.journal.exists())
        self.assertIsNone(self.session.state()["service_error"])

    async def test_external_edit_is_untouched_and_restore_remains_retryable(self):
        await self.move()
        self.service.external_edit = True
        with self.assertRaisesRegex(UserError, "override was edited"):
            await self.session.restore()
        self.assertEqual(self.service.port, ALTERNATE)
        self.assertEqual(self.service.restarts, 1)
        self.assertFalse(self.session.settings.enabled)
        self.assertFalse(self.session.proxy.running)
        self.assertEqual(read_json(self.journal)["phase"], "restoring")
        self.service.external_edit = False
        await self.session.restore()
        self.assertEqual(self.service.port, LISTENER[1])
        self.assertFalse(self.journal.exists())

    async def test_recover_interruption_between_config_save_and_commit(self):
        transaction = Transaction("moving", NAME, ALTERNATE, Settings())
        self.service.override = (NAME, ALTERNATE)
        self.service.port = ALTERNATE
        atomic_json(self.journal, transaction.json())
        source = transaction.source
        atomic_json(self.path, Settings(True, source.id, (source,)).json())
        restarted = await self.open_session()
        self.assertEqual(self.service.port, LISTENER[1])
        self.assertFalse(self.journal.exists())
        self.assertEqual(restarted.settings, Settings())
        self.assertFalse(restarted.proxy.running)

    async def test_recover_interrupted_restore_before_setting_change(self):
        await self.move()
        self.assertTrue(self.session.settings.enabled)
        await self.session.close()
        atomic_json(self.journal, read_json(self.journal) | {"phase": "restoring"})
        restarted = await self.open_session()
        self.assertFalse(restarted.settings.enabled)
        self.assertFalse(restarted.proxy.running)
        self.assertEqual(self.service.port, LISTENER[1])
        self.assertFalse(self.journal.exists())

    async def test_corrupt_journal_preserves_file_and_disables_service_actions(self):
        self.journal.write_text("invalid", encoding="utf-8")
        restarted = await self.open_session()
        self.assertIn("Cannot read the migration journal", restarted.state()["service_error"])
        self.assertEqual((await restarted.inspect_service())["kind"], "recovery")
        self.assertEqual(self.journal.read_text(), "invalid")
        self.assertEqual(self.service.restarts, 0)


class AdapterTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.service = SteamDeckService.__new__(SteamDeckService)
        self.service.home = Path(directory.name)
        self.service.uid = os.geteuid()
        self.drop_ins = self.service.home / ".config" / "systemd" / "user" / (UNIT + ".d")

    def test_exclusive_override_write_and_removal_preserve_other_files(self):
        self.service.install(NAME, ALTERNATE)
        original = self.drop_ins / NAME
        unrelated = self.drop_ins / "20-custom.conf"
        unrelated.write_bytes(b"other")
        self.assertEqual(original.read_bytes(), drop_in_contents(ALTERNATE))
        self.assertEqual(original.stat().st_uid, os.geteuid())
        with self.assertRaisesRegex(UserError, "could not be accessed safely"):
            self.service.install(NAME, ALTERNATE + 1)
        self.assertEqual(original.read_bytes(), drop_in_contents(ALTERNATE))
        self.service.remove(NAME, ALTERNATE)
        self.assertFalse(original.exists())
        self.assertEqual(unrelated.read_bytes(), b"other")

    def test_symlink_directory_is_rejected(self):
        target = self.service.home / "other"
        target.mkdir()
        (self.service.home / ".config").symlink_to(target, target_is_directory=True)
        with self.assertRaisesRegex(UserError, "could not be accessed safely"):
            self.service.install(NAME, ALTERNATE)
        self.assertEqual(list(target.iterdir()), [])

    def test_edited_or_symlink_override_is_left_in_place(self):
        self.service.install(NAME, ALTERNATE)
        override = self.drop_ins / NAME
        override.write_bytes(b"external edit")
        with self.assertRaisesRegex(UserError, "edited or replaced"):
            self.service.remove(NAME, ALTERNATE)
        self.assertEqual(override.read_bytes(), b"external edit")
        override.unlink()
        target = self.service.home / "unrelated"
        target.write_bytes(drop_in_contents(ALTERNATE))
        override.symlink_to(target)
        with self.assertRaises(UserError):
            self.service.remove(NAME, ALTERNATE)
        self.assertTrue(override.is_symlink())
        self.assertEqual(target.read_bytes(), drop_in_contents(ALTERNATE))

    def test_partial_transaction_staging_file_is_cleaned_up(self):
        self.drop_ins.mkdir(parents=True)
        temp = self.drop_ins / f".{NAME}.tmp"
        temp.write_bytes(drop_in_contents(ALTERNATE)[:17])
        self.service.remove(NAME, ALTERNATE)
        self.assertFalse(temp.exists())

    @unittest.skipUnless(Path("/proc/net/udp").exists(), "Linux socket tables required")
    def test_socket_owner_is_verified_against_real_proc_socket_tables(self):
        self.service.executable = Path("/proc/self/exe").readlink()
        self.service.unit_file = self.service.home / UNIT
        props = {
            "LoadState": "loaded",
            "FragmentPath": str(self.service.unit_file),
            "Description": "Steam Deck Gyro DSU Server",
            "ExecStart": f"{{ path={self.service.executable} ; argv[]={self.service.executable} ; }}",
            "ActiveState": "active",
            "MainPID": str(os.getpid()),
            "NeedDaemonReload": "no",
        }
        with patch.object(self.service, "_systemctl", return_value=props), udp() as sock:
            _, port = sock.getsockname()
            self.service.verify_owner(port)
            with self.assertRaisesRegex(UserError, "does not advertise SDGYRO_SERVER_PORT"):
                self.service.verify_owner(port, check_support=True)
            with patch.object(self.service, "_socket_inodes", return_value={"socket:[0]"}):
                with self.assertRaisesRegex(UserError, "Could not prove"):
                    self.service.verify_owner(port)

    def test_owner_matching_includes_ipv4_wildcard(self):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind(("0.0.0.0", 0))
            expected = os.readlink(f"/proc/self/fd/{sock.fileno()}")
            self.assertIn(expected, self.service._socket_inodes(sock.getsockname()[1]))
