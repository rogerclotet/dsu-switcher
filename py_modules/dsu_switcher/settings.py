"""Persistent settings and IPv4 endpoint validation."""

import asyncio
import ipaddress
import json
import os
import re
import socket
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

LISTENER = ("127.0.0.1", 26760)
MAX_SOURCES = 32
HOST_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII)
SOURCE_ID = re.compile(r"[a-zA-Z0-9_-]{1,64}", re.ASCII)


class UserError(Exception):
    """An error that can be shown directly in the QAM."""


def parse_port(value):
    if type(value) is not int or not 1 <= value <= 65535:
        raise UserError("Enter a UDP port from 1 to 65535.")
    return value


def parse_host(value):
    if not isinstance(value, str):
        raise UserError("Enter an IPv4 address or hostname.")
    value = value.strip().lower()
    labels = value.removesuffix(".").split(".")
    if len(value) > 254 or not all(HOST_LABEL.fullmatch(label) for label in labels):
        raise UserError("Enter an IPv4 address or hostname, without a scheme or port.")
    return value


@dataclass(frozen=True)
class Source:
    id: str
    name: str
    host: str
    port: int

    @classmethod
    def parse(cls, raw):
        if not isinstance(raw, dict):
            raise UserError("Invalid DSU source.")
        identity, name = raw.get("id"), raw.get("name")
        if not isinstance(identity, str) or not SOURCE_ID.fullmatch(identity):
            raise UserError("Invalid DSU source ID.")
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 60 or not name.strip().isprintable():
            raise UserError("Enter a source name of 1 to 60 printable characters.")
        return cls(identity, name.strip(), parse_host(raw.get("host")), parse_port(raw.get("port")))


@dataclass(frozen=True)
class Settings:
    enabled: bool = False
    default_source: str | None = None
    sources: tuple[Source, ...] = ()

    @classmethod
    def parse(cls, raw):
        if (
            not isinstance(raw, dict)
            or type(raw.get("schema_version")) is not int
            or raw["schema_version"] != 1
            or raw.get("listen_host", LISTENER[0]) != LISTENER[0]
            or type(raw.get("listen_port", LISTENER[1])) is not int
            or raw.get("listen_port", LISTENER[1]) != LISTENER[1]
            or type(raw.get("enabled")) is not bool
            or not isinstance(raw.get("sources"), list)
            or "default_source" not in raw
        ):
            raise UserError("Unsupported or invalid settings schema.")
        if len(raw["sources"]) > MAX_SOURCES:
            raise UserError(f"DSU Switcher supports up to {MAX_SOURCES} sources.")
        sources = tuple(Source.parse(source) for source in raw["sources"])
        ids = {source.id for source in sources}
        default = raw["default_source"]
        if len(ids) != len(sources):
            raise UserError("Source IDs must be unique.")
        if default is not None and (not isinstance(default, str) or default not in ids):
            raise UserError("The startup default must be an existing source.")
        if raw["enabled"] and default is None:
            raise UserError("Choose a startup default before enabling forwarding.")
        return cls(raw["enabled"], default, sources)

    def json(self):
        return {
            "schema_version": 1,
            "listen_host": LISTENER[0],
            "listen_port": LISTENER[1],
            "enabled": self.enabled,
            "default_source": self.default_source,
            "sources": [asdict(source) for source in self.sources],
        }

    def source(self, identity):
        for source in self.sources:
            if source.id == identity:
                return source
        raise UserError("That source no longer exists.")


def sync_directory(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def atomic_json(path: Path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(data, file, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, path)
        sync_directory(path.parent)
    finally:
        Path(temp).unlink(missing_ok=True)


def read_json(path: Path):
    with path.open(encoding="utf-8") as file:
        data = file.read(65537)
    if len(data) > 65536:
        raise UserError(f"{path.name} exceeds 64 KiB.")
    return json.loads(data)


async def resolve(source: Source, listener=LISTENER):
    try:
        records = await asyncio.wait_for(
            asyncio.get_running_loop().getaddrinfo(
                source.host, source.port, family=socket.AF_INET,
                type=socket.SOCK_DGRAM, proto=socket.IPPROTO_UDP,
            ), timeout=2,
        )
    except (OSError, TimeoutError) as error:
        raise UserError(f"Could not resolve {source.host} to an IPv4 address.") from error
    endpoints = list(dict.fromkeys(row[4] for row in records))
    if not endpoints:
        raise UserError(f"{source.host} has no IPv4 address.")
    for host, port in endpoints:
        address = ipaddress.IPv4Address(host)
        if address.is_unspecified or address.is_multicast or address.is_reserved or address.packed[0] == 0:
            raise UserError(f"{host} is not a unicast DSU endpoint.")
        if port == listener[1]:
            if address.is_loopback or host == listener[0]:
                raise UserError("This source points back to the DSU Switcher listener.")
            # Local routes choose the destination itself as the source on Linux.
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                try:
                    probe.connect((host, port))
                except OSError:
                    continue
                if probe.getsockname()[0] == host:
                    raise UserError("This source uses the listener port on this device.")
    return endpoints[0]
