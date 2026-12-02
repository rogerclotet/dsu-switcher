"""Adapter for the upstream SteamDeckGyroDSU user service on SteamOS."""

import errno
import os
import pwd
import re
import stat
import subprocess
import sys
from contextlib import contextmanager, suppress
from pathlib import Path

from .proxy import bind_listener
from .settings import LISTENER, UserError

UNIT = "sdgyrodsu.service"
PORT_VARIABLE = "SDGYRO_SERVER_PORT"
DROP_IN = re.compile(r"90-dsu-switcher-[a-f0-9]{32}\.conf")
PROPERTIES = (
    "LoadState", "ActiveState", "MainPID", "FragmentPath", "Description",
    "ExecStart", "EnvironmentFiles", "UnsetEnvironment", "NeedDaemonReload",
)
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def port_free(endpoint):
    try:
        with bind_listener(endpoint):
            return True
    except OSError as error:
        if error.errno == errno.EADDRINUSE:
            return False
        raise


def drop_in_contents(port):
    return f'[Service]\nEnvironment="{PORT_VARIABLE}={port}"\n'.encode()


class SteamDeckService:
    def __init__(self, username, decky_home):
        if sys.platform != "linux" or not username or not decky_home:
            raise UserError("Decky did not identify a Linux desktop user.")
        account = pwd.getpwnam(username)
        self.uid = account.pw_uid
        self.home = Path(account.pw_dir)
        if self.uid == 0 or os.geteuid() != self.uid or self.home != Path(decky_home):
            raise UserError("Run DSU Switcher as Decky’s desktop user to manage its systemd service.")
        self.run_dir = Path(f"/run/user/{self.uid}")
        self.unit_file = self.home / ".config" / "systemd" / "user" / UNIT
        self.executable = self.home / "sdgyrodsu" / "sdgyrodsu"

    def _systemctl(self, action):
        arguments = {
            "show": ["show", *[f"--property={prop}" for prop in PROPERTIES], UNIT],
            "reload": ["daemon-reload"],
            "restart": ["restart", UNIT],
        }
        try:
            if self.run_dir.stat().st_uid != self.uid or not stat.S_ISSOCK((self.run_dir / "bus").stat().st_mode):
                raise UserError("The Decky desktop user’s systemd session bus is unavailable.")
            result = subprocess.run(
                ["/usr/bin/systemctl", "--user", "--no-pager", "--no-ask-password", *arguments[action]],
                env={"HOME": str(self.home), "XDG_RUNTIME_DIR": str(self.run_dir),
                     "DBUS_SESSION_BUS_ADDRESS": f"unix:path={self.run_dir}/bus", "LC_ALL": "C"},
                text=True, capture_output=True, check=True, timeout=4 if action == "show" else 12,
            )
        except subprocess.CalledProcessError as error:
            detail = " ".join(error.stderr.split())[:300]
            raise UserError(f"systemd {action} failed. {detail or 'Check the SteamDeckGyroDSU service in Desktop Mode.'}") from error
        except subprocess.TimeoutExpired as error:
            raise UserError(f"systemd {action} timed out. Check the user service in Desktop Mode.") from error
        except OSError as error:
            raise UserError("Could not reach the Decky desktop user’s systemd session.") from error
        return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)

    def _installed_unit(self):
        properties = self._systemctl("show")
        expected_exec = f"{{ path={self.executable} ; argv[]={self.executable} ;"
        if (
            properties.get("LoadState") != "loaded"
            or properties.get("FragmentPath") != str(self.unit_file)
            or properties.get("Description") != "Steam Deck Gyro DSU Server"
            or not properties.get("ExecStart", "").startswith(expected_exec)
            or properties.get("ExecStart", "").count("{ path=") != 1
        ):
            raise UserError("Could not verify the official SteamDeckGyroDSU unit and executable. Use manual setup.")
        return properties

    def _socket_inodes(self, port):
        port_hex = f"{port:04X}"
        inodes = set()
        for table, addresses in (
            ("udp", {"00000000", "0100007F"}),
            ("udp6", {"0" * 32, "0000000000000000FFFF00000100007F"}),
        ):
            with Path(f"/proc/net/{table}").open() as file:
                next(file, None)
                for line in file:
                    fields = line.split()
                    address, _, local_port = fields[1].partition(":")
                    if address in addresses and local_port == port_hex:
                        inodes.add(f"socket:[{fields[9]}]")
        return inodes

    def verify_owner(self, port, *, check_support=False):
        try:
            props = self._installed_unit()
            pid = int(props.get("MainPID", "0"))
            if pid <= 0 or props.get("ActiveState") != "active":
                raise UserError(f"{UNIT} is not active.")
            process = Path(f"/proc/{pid}")
            exe = process / "exe"
            if (
                process.stat().st_uid != self.uid
                or exe.readlink() != self.executable
                or not exe.samefile(self.executable)
            ):
                raise UserError("The running process is not the expected SteamDeckGyroDSU executable.")
            inodes = self._socket_inodes(port)
            process_sockets = set()
            for fd in process.joinpath("fd").iterdir():
                with suppress(FileNotFoundError):
                    process_sockets.add(str(fd.readlink()))
            if not inodes or not inodes.issubset(process_sockets):
                raise UserError(f"Could not prove that {UNIT} owns UDP port {port}. Use manual setup.")
            if check_support:
                if (
                    props.get("NeedDaemonReload") != "no"
                    or props.get("EnvironmentFiles")
                    or PORT_VARIABLE in props.get("UnsetEnvironment", "")
                ):
                    raise UserError("The unit has pending changes or custom environment settings. Use manual setup.")
                with exe.open("rb") as file:
                    contents = file.read(16 * 1024 * 1024)
                if (not contents.startswith(b"\x7fELF") or
                        PORT_VARIABLE.encode() + b"\0" not in contents):
                    raise UserError(f"The installed SteamDeckGyroDSU executable does not advertise {PORT_VARIABLE}. Update it or use manual setup.")
        except (OSError, ValueError, IndexError) as error:
            raise UserError(f"Could not inspect the owner of UDP port {port}. Use manual setup.") from error

    def inspect(self):
        if port_free(LISTENER):
            return False
        self.verify_owner(LISTENER[1], check_support=True)
        with self._drop_in_dir(create=False) as directory:
            if directory is not None and any(
                DROP_IN.fullmatch(name) or name == "90-dsu-switcher.conf"
                for name in os.listdir(directory)
            ):
                raise UserError("A DSU Switcher override already exists. Read the recovery instructions before continuing.")
        return True

    @contextmanager
    def _drop_in_dir(self, *, create):
        descriptors = []
        try:
            descriptors.append(os.open(self.home, DIR_FLAGS))
            if os.fstat(descriptors[0]).st_uid != self.uid:
                raise UserError("The desktop home belongs to another user. Use manual setup.")
            names = (".config", "systemd", "user", UNIT + ".d")
            for name in names:
                parent = descriptors[-1]
                try:
                    descriptor = os.open(name, DIR_FLAGS, dir_fd=parent)
                except FileNotFoundError:
                    if not create:
                        yield None
                        return
                    with suppress(FileExistsError):
                        os.mkdir(name, mode=0o755, dir_fd=parent)
                        os.fsync(parent)
                    descriptor = os.open(name, DIR_FLAGS, dir_fd=parent)
                descriptors.append(descriptor)
                if os.fstat(descriptor).st_uid != self.uid:
                    raise UserError("A systemd configuration directory belongs to another user. Use manual setup.")
            yield descriptors[-1]
        except OSError as error:
            raise UserError("The systemd override could not be accessed safely. Check the unit directory in Desktop Mode.") from error
        finally:
            for descriptor in reversed(descriptors):
                os.close(descriptor)

    def install(self, name, port):
        if not DROP_IN.fullmatch(name):
            raise UserError("Invalid systemd override filename.")
        with self._drop_in_dir(create=True) as directory:
            # Open relative to the anchored directory and publish with link(),
            # which cannot overwrite a file created after inspection.
            temp = f".{name}.tmp"
            fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
                         mode=0o644, dir_fd=directory)
            try:
                with os.fdopen(fd, "wb") as file:
                    file.write(drop_in_contents(port))
                    file.flush()
                    os.fsync(file.fileno())
                os.link(temp, name, src_dir_fd=directory, dst_dir_fd=directory, follow_symlinks=False)
                os.fsync(directory)
            finally:
                os.unlink(temp, dir_fd=directory)
                os.fsync(directory)

    def remove(self, name, port):
        if not DROP_IN.fullmatch(name):
            raise UserError("Invalid systemd override filename.")
        with self._drop_in_dir(create=False) as directory:
            if directory is None:
                return
            # A process killed between writing the temp file and linking the
            # final file can leave this transaction's staging file behind.
            temp = f".{name}.tmp"
            for candidate in (name, temp):
                try:
                    fd = os.open(candidate, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
                except FileNotFoundError:
                    continue
                with os.fdopen(fd, "rb") as file:
                    info = os.fstat(file.fileno())
                    expected = drop_in_contents(port)
                    valid = stat.S_ISREG(info.st_mode) and info.st_uid == self.uid
                    if valid:
                        contents = file.read(len(expected) + 1)
                        valid = contents == expected or (candidate == temp and expected.startswith(contents))
                    current = os.stat(candidate, dir_fd=directory, follow_symlinks=False)
                    if not valid or (info.st_dev, info.st_ino, info.st_ctime_ns) != (
                        current.st_dev, current.st_ino, current.st_ctime_ns
                    ):
                        raise UserError(f"{candidate} was edited or replaced. It was left in place for manual recovery.")
                    os.unlink(candidate, dir_fd=directory)
                    os.fsync(directory)

    def restart(self):
        self._installed_unit()
        self._systemctl("reload")
        self._installed_unit()
        self._systemctl("restart")


def alternate_port(excluded):
    for port in range(26762, 26862):
        if port not in excluded and port_free(("0.0.0.0", port)):
            return port
    raise UserError("Could not find a free alternate UDP port from 26762 through 26861.")
