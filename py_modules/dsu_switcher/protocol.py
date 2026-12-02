"""Cemuhook DSU framing, cache selectors and isolated health checks."""

import asyncio
import secrets
import socket
import struct
import zlib

VERSION = 0x100000
PORT_INFO = 0x100001
PAD_DATA = 0x100002
MAX_PACKET = 1024
HEADER = struct.Struct("<4sHHIII")
ZERO_CRC = bytes(4)


def crc(data):
    return zlib.crc32(data[12:], zlib.crc32(ZERO_CRC, zlib.crc32(data[:8])))


def packet(magic, identity, kind, payload=b""):
    data = HEADER.pack(magic, 1001, len(payload) + 4, 0, identity, kind) + payload
    return data[:8] + struct.pack("<I", crc(data)) + data[12:]


def decode(data, magic):
    if not HEADER.size <= len(data) <= MAX_PACKET:
        return None
    prefix, version, length, checksum, identity, kind = HEADER.unpack_from(data)
    if prefix != magic or not 1 <= version <= 1001:
        return None
    if length != len(data) - 16:
        # SteamDeckGyroDSU 2.1.x includes two zero alignment bytes in the
        # version datagram and CRC, omits them from the declared length,
        # and leaves the event type at zero.
        if not (magic == b"DSUS" and kind == 0 and version == 1001 and length == 6
                and len(data) == 24 and data[20:] == b"\xe9\x03\0\0"):
            return None
        kind = VERSION
    if crc(data) != checksum:
        return None
    return identity, kind, data[HEADER.size:16 + length]


def request(data):
    """Return a cache key for known messages, or (kind, None) for extensions."""
    message = decode(data, b"DSUC")
    if message is None:
        return None
    identity, kind, payload = message
    if kind == VERSION:
        return (kind, (identity, kind)) if not payload else None
    if kind == PORT_INFO:
        if not 5 <= len(payload) <= 8:
            return None
        count, = struct.unpack_from("<i", payload)
        slots = payload[4:4 + count]
        if not 1 <= count <= 4 or len(slots) != count or any(slot > 3 for slot in slots):
            return None
        return kind, (identity, kind, tuple(sorted(set(slots))))
    if kind == PAD_DATA:
        if len(payload) != 8:
            return None
        flags, slot = payload[:2]
        if flags > 3 or (flags & 1 and slot > 3):
            return None
        return kind, (identity, kind, flags, slot if flags & 1 else None,
                      payload[2:] if flags & 2 else None)
    return kind, None


def response(data):
    message = decode(data, b"DSUS")
    if message is None:
        return None
    _, kind, payload = message
    if kind == VERSION and (len(payload) != 2 or payload == b"\0\0"):
        return None
    if kind in (PORT_INFO, PAD_DATA):
        if len(payload) != (12 if kind == PORT_INFO else 80) or payload[0] > 3 or payload[1] > 2:
            return None
    return message


async def probe(endpoint, timeout=1.2):
    """Query version and slot zero without subscribing to motion."""
    loop = asyncio.get_running_loop()
    identity = secrets.randbits(32)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setblocking(False)
            sock.connect(endpoint)
            await loop.sock_sendall(sock, packet(b"DSUC", identity, VERSION))
            await loop.sock_sendall(sock, packet(b"DSUC", identity, PORT_INFO, b"\x01\0\0\0\0\0\0\0"))
            deadline = loop.time() + timeout
            while (remaining := deadline - loop.time()) > 0:
                data = await asyncio.wait_for(loop.sock_recv(sock, MAX_PACKET + 1), remaining)
                message = response(data)
                if message is not None:
                    _, kind, payload = message
                    # Standard servers send their own ID. SteamDeckGyroDSU
                    # echoes the request ID. The connected socket isolates both.
                    if kind == VERSION or (kind == PORT_INFO and payload[0] == 0):
                        return True
    except (TimeoutError, OSError):
        pass
    return False

