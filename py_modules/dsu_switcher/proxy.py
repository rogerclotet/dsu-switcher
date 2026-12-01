"""Nonblocking, bounded DSU forwarding on the Decky asyncio event loop."""

import asyncio
import errno
import socket
import time
from dataclasses import dataclass, field

from . import protocol
from .settings import LISTENER, UserError

MAX_CLIENTS = 32
MAX_CACHED = 24
CLIENT_TTL = 20
RETIRED_TTL = 10
MAX_RETIRED = 1024
CALLBACK_LIMIT = 32
CLEANUP_INTERVAL = 2


def bind_listener(endpoint):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.setblocking(False)
        sock.bind(endpoint)
    except BaseException:
        sock.close()
        raise
    return sock


@dataclass
class Client:
    socket: socket.socket
    activity: float
    cache: dict = field(default_factory=dict)


class Proxy:
    def __init__(self, listener=LISTENER, *, max_clients=MAX_CLIENTS,
                 client_ttl=CLIENT_TTL, cleanup_interval=CLEANUP_INTERVAL):
        self.listener = listener
        self.max_clients = max_clients
        self.client_ttl = client_ttl
        self.cleanup_interval = cleanup_interval
        self.loop = asyncio.get_running_loop()
        self.sock = None
        self.upstream = None
        self.clients = {}
        self.retired = {}
        self.generation = 0
        self.last_response = None
        self.cleanup = None

    @property
    def running(self):
        return self.sock is not None

    def start(self, upstream):
        if self.running:
            self.switch(upstream)
            return
        try:
            self._open_upstream(upstream).close()
        except OSError as error:
            raise UserError(f"Could not connect to UDP upstream: {error.strerror}.") from error
        try:
            self.sock = bind_listener(self.listener)
        except OSError as error:
            host, port = self.listener
            if error.errno == errno.EADDRINUSE:
                raise UserError(f"{host}:{port} is already in use. Open Manage SteamDeckGyroDSU to inspect the port.") from error
            raise UserError(f"Could not open UDP listener {host}:{port}: {error.strerror}.") from error
        self.upstream = upstream
        self.loop.add_reader(self.sock, self._downstream)
        self.cleanup = self.loop.call_later(self.cleanup_interval, self._prune)

    def _open_upstream(self, upstream):
        for _ in range(8):
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.setblocking(False)
                sock.connect(upstream)
                if self.retired.get(sock.getsockname(), 0) <= self.loop.time():
                    return sock
            except BaseException:
                sock.close()
                raise
            sock.close()
        raise OSError(errno.EAGAIN, "could not allocate a fresh upstream socket")

    def switch(self, upstream):
        if upstream == self.upstream:
            return
        now = self.loop.time()
        replacement = {}
        try:
            for address, client in self.clients.items():
                if now - client.activity < self.client_ttl:
                    # Reserve replacement ports while the old sockets are still
                    # bound, so queued datagrams cannot target the new sockets.
                    replacement[address] = self._open_upstream(upstream)
            if not replacement:
                self._open_upstream(upstream).close()
        except OSError as error:
            for sock in replacement.values():
                sock.close()
            raise UserError(f"Could not switch UDP upstream: {error.strerror}.") from error
        self.generation += 1
        self.upstream = upstream
        self.last_response = None
        for address, client in list(self.clients.items()):
            sock = replacement.get(address)
            if sock is None:
                self._drop(address)
                continue
            self._retire_upstream(client.socket)
            client.socket = sock
            self.loop.add_reader(sock, self._upstream, address, sock, self.generation)
            self._expire_requests(client, now)
            for _, _, data in sorted(client.cache.values(), key=lambda entry: entry[0]):
                self._send(sock, data)

    def stop(self):
        if self.cleanup is not None:
            self.cleanup.cancel()
            self.cleanup = None
        if self.sock is not None:
            self._close_socket(self.sock)
            self.sock = None
        for address in list(self.clients):
            self._drop(address)
        self.generation += 1
        self.upstream = self.last_response = None

    def _close_socket(self, sock):
        self.loop.remove_reader(sock)
        sock.close()

    def _retire_upstream(self, sock):
        # A quick A → B → A switch can otherwise reuse A's original UDP
        # endpoint while A is still sending its previous subscription.
        local = sock.getsockname()
        self.retired.pop(local, None)
        self.retired[local] = self.loop.time() + RETIRED_TTL
        if len(self.retired) > MAX_RETIRED:
            del self.retired[next(iter(self.retired))]
        self._close_socket(sock)

    def _drop(self, address):
        self._retire_upstream(self.clients.pop(address).socket)

    def _expire_requests(self, client, now):
        for key, (_, expires, _) in list(client.cache.items()):
            if now >= expires:
                del client.cache[key]

    def _prune(self):
        now = self.loop.time()
        for address, expires in list(self.retired.items()):
            if now >= expires:
                del self.retired[address]
        for address, client in list(self.clients.items()):
            if now - client.activity >= self.client_ttl:
                self._drop(address)
            else:
                self._expire_requests(client, now)
        self.cleanup = self.loop.call_later(self.cleanup_interval, self._prune)

    @staticmethod
    def _send(sock, data, address=None):
        try:
            if address is None:
                sock.send(data)
            else:
                sock.sendto(data, address)
        except OSError:
            # UDP may drop packets or surface an ICMP error. DSU clients retry.
            pass

    def _downstream(self):
        for _ in range(CALLBACK_LIMIT):
            try:
                data, address = self.sock.recvfrom(protocol.MAX_PACKET + 1)
            except OSError:
                return
            parsed = protocol.request(data)
            if parsed is None:
                continue
            kind, key = parsed
            now = self.loop.time()
            client = self.clients.get(address)
            if client is None:
                if len(self.clients) >= self.max_clients:
                    continue
                try:
                    sock = self._open_upstream(self.upstream)
                except OSError:
                    continue
                client = self.clients[address] = Client(sock, now)
                self.loop.add_reader(sock, self._upstream, address, sock, self.generation)
            client.activity = now
            if key is not None:
                client.cache.pop(key, None)
                if len(client.cache) == MAX_CACHED:
                    del client.cache[next(iter(client.cache))]
                ttl = 5 if kind == protocol.PAD_DATA else 15
                client.cache[key] = (kind, now + ttl, data)
            self._send(client.socket, data)

    def _upstream(self, address, sock, generation):
        if generation != self.generation or self.sock is None:
            return
        client = self.clients.get(address)
        if client is None or client.socket is not sock:
            return
        for _ in range(CALLBACK_LIMIT):
            try:
                data = sock.recv(protocol.MAX_PACKET + 1)
            except OSError:
                return
            message = protocol.response(data)
            if message is not None:
                if message[1] in (protocol.VERSION, protocol.PORT_INFO, protocol.PAD_DATA):
                    self.last_response = time.time()
                self._send(self.sock, data, address)
