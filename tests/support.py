import asyncio
import socket
import struct
import sys
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "py_modules"))


def wire(magic, identity, kind, payload=b"", *, align=False):
    """Build test datagrams independently of the plugin's encoder."""
    header = struct.pack("<4sHHIII", magic, 1001, 4 + len(payload), 0, identity, kind)
    packet = header + payload + (b"\0\0" if align else b"")
    return packet[:8] + struct.pack("<I", zlib.crc32(packet)) + packet[12:]


def udp():
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(("127.0.0.1", 0))
    sock.setblocking(False)
    return sock


class MockDSU:
    def __init__(self, identity, *, padded_version=False, silent=False):
        self.socket = udp()
        self.endpoint = self.socket.getsockname()
        self.identity = identity
        self.padded_version = padded_version
        self.silent = silent
        self.received = asyncio.Queue()
        self.loop = asyncio.get_running_loop()
        self.loop.add_reader(self.socket, self.read)

    def close(self):
        self.loop.remove_reader(self.socket)
        self.socket.close()

    def read(self):
        data, address = self.socket.recvfrom(65536)
        self.received.put_nowait((data, address))
        if self.silent or len(data) < 20:
            return
        kind, = struct.unpack_from("<I", data, 16)
        if kind == 0x100000:
            reply = wire(b"DSUS", self.identity, 0 if self.padded_version else kind,
                         struct.pack("<H", 1001), align=self.padded_version)
        elif kind == 0x100001:
            reply = wire(b"DSUS", self.identity, kind, b"\x00\x02\x02\x01" + bytes(8))
        elif kind == 0x100002:
            slot = data[21] if data[20] & 1 else 0
            reply = wire(b"DSUS", self.identity, kind, bytes((slot, 2, 2, 1)) + bytes(7) + b"\x01" + bytes(68))
        else:
            reply = wire(b"DSUS", self.identity, kind, data[20:])
        self.socket.sendto(reply, address)

    async def next(self):
        return await asyncio.wait_for(self.received.get(), 1)
