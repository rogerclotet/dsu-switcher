import asyncio
import errno
import socket
import struct
import unittest
from unittest.mock import patch

from support import MockDSU, udp, wire

from dsu_switcher import protocol
from dsu_switcher.proxy import MAX_CACHED, Proxy
from dsu_switcher.settings import UserError

CLIENT = 0x01020304
DISCOVER = wire(b"DSUC", CLIENT, protocol.PORT_INFO, struct.pack("<iBBBB", 4, 0, 1, 2, 3))
VERSION = wire(b"DSUC", CLIENT, protocol.VERSION)


def subscribe(slot, client=CLIENT):
    return wire(b"DSUC", client, protocol.PAD_DATA, bytes((1, slot)) + bytes(6))


class ProtocolTests(unittest.TestCase):
    def test_reference_encoding_and_both_version_formats(self):
        self.assertEqual(protocol.packet(b"DSUC", CLIENT, protocol.VERSION), VERSION)
        standard = wire(b"DSUS", 9, protocol.VERSION, b"\xe9\x03")
        legacy = wire(b"DSUS", CLIENT, 0, b"\xe9\x03", align=True)
        self.assertEqual(protocol.response(standard), (9, protocol.VERSION, b"\xe9\x03"))
        self.assertEqual(protocol.response(legacy), (CLIENT, protocol.VERSION, b"\xe9\x03"))
        self.assertIsNone(protocol.response(wire(b"DSUS", 9, 0, b"\xe9\x03", align=True)[:-1]))
        self.assertIsNone(protocol.response(wire(b"DSUS", 9, 0, b"\xe8\x03", align=True)))

    def test_rejects_bad_crc_magic_length_and_request_shape(self):
        invalid = (
            DISCOVER[:-1], DISCOVER + b"x",
            DISCOVER[:8] + b"\0" * 4 + DISCOVER[12:],
            wire(b"DSUS", CLIENT, protocol.PORT_INFO, b"12345"),
            wire(b"DSUC", CLIENT, protocol.PORT_INFO, struct.pack("<iB", 2, 0)),
            wire(b"DSUC", CLIENT, protocol.PORT_INFO, struct.pack("<iB", -1, 0)),
            wire(b"DSUC", CLIENT, protocol.PORT_INFO, struct.pack("<iB", 1, 4)),
            wire(b"DSUC", CLIENT, protocol.PAD_DATA, b"\x04" + bytes(7)),
            subscribe(4), wire(b"DSUC", CLIENT, protocol.VERSION, b"\0"),
            wire(b"DSUC", CLIENT, 0x110001, bytes(protocol.MAX_PACKET)),
        )
        for data in invalid:
            with self.subTest(data=data[:30]):
                self.assertIsNone(protocol.request(data))

    def test_cache_keys_ignore_unused_fields_preserve_selector_and_identity(self):
        mac = b"\x01\x02\x03\x04\x05\x06"
        first = wire(b"DSUC", CLIENT, protocol.PAD_DATA, b"\x02\x00" + mac)
        same = wire(b"DSUC", CLIENT, protocol.PAD_DATA, b"\x02\xff" + mac)
        other = wire(b"DSUC", CLIENT, protocol.PAD_DATA, b"\x03\x00" + mac)
        self.assertEqual(protocol.request(first), protocol.request(same))
        self.assertNotEqual(protocol.request(first), protocol.request(other))
        self.assertNotEqual(protocol.request(subscribe(0)), protocol.request(subscribe(0, CLIENT + 1)))
        self.assertNotEqual(protocol.request(subscribe(0)), protocol.request(subscribe(1)))


class RelayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.loop = asyncio.get_running_loop()
        self.server = MockDSU(0x111)
        self.addCleanup(self.server.close)
        self.alt = MockDSU(0x222)
        self.addCleanup(self.alt.close)
        self.proxy = Proxy(("127.0.0.1", 0))
        self.addCleanup(self.proxy.stop)
        self.proxy.start(self.server.endpoint)

    def client(self):
        client = udp()
        self.addCleanup(client.close)
        return client

    def send(self, client, packet):
        client.sendto(packet, self.proxy.sock.getsockname())

    async def read(self, client, timeout=1):
        packet, address = await asyncio.wait_for(self.loop.sock_recvfrom(client, 65536), timeout)
        self.assertEqual(address, self.proxy.sock.getsockname())
        return packet

    async def test_bidirectional_and_separate_clients(self):
        first, second = self.client(), self.client()
        requests = (DISCOVER, subscribe(1, CLIENT + 1))
        self.assertIsNone(self.proxy.last_response)
        self.send(first, requests[0])
        self.send(second, requests[1])
        pairs = dict([await self.server.next(), await self.server.next()])
        self.assertEqual(set(pairs), set(requests))
        self.assertNotEqual(pairs[requests[0]], pairs[requests[1]])
        first_reply, second_reply = await self.read(first), await self.read(second)
        self.assertEqual(protocol.response(first_reply)[:2], (self.server.identity, protocol.PORT_INFO))
        self.assertEqual(protocol.response(second_reply)[2][0], 1)
        self.assertIsNotNone(self.proxy.last_response)

    async def test_switch_replays_selectors_and_discards_stale_responses(self):
        client = self.client()
        old_address = None
        original_requests = (DISCOVER, subscribe(0), subscribe(1))
        for request in original_requests:
            self.send(client, request)
            sent, old_address = await self.server.next()
            self.assertEqual(request, sent)
            await self.read(client)
        old_socket = self.proxy.clients[client.getsockname()].socket
        previous_generation = self.proxy.generation
        self.proxy.switch(self.alt.endpoint)
        self.assertEqual(old_socket.fileno(), -1)
        self.assertIsNone(self.proxy.last_response)
        reply = wire(b"DSUS", self.server.identity, protocol.VERSION, b"\xe9\x03")
        self.server.socket.sendto(reply, old_address)
        self.proxy._upstream(client.getsockname(), old_socket, previous_generation)
        replayed = dict([await self.alt.next() for _ in original_requests])
        self.assertEqual(set(replayed), set(original_requests))
        self.assertEqual(len(set(replayed.values())), 1)
        for _ in original_requests:
            self.assertEqual(protocol.response(await self.read(client))[0], self.alt.identity)
        with self.assertRaises(TimeoutError):
            await self.read(client, timeout=0.05)

    async def test_unrelated_peer_and_malformed_replies_are_filtered(self):
        client, rogue = self.client(), self.client()
        self.server.silent = True
        self.send(client, VERSION)
        _, address = await self.server.next()
        valid = wire(b"DSUS", 12, protocol.VERSION, b"\xe9\x03")
        rogue.sendto(valid, address)
        self.server.socket.sendto(valid[:-1], address)
        self.server.socket.sendto(b"noise", address)
        with self.assertRaises(TimeoutError):
            await self.read(client, timeout=0.05)
        self.assertIsNone(self.proxy.last_response)
        self.server.socket.sendto(valid, address)
        self.assertEqual(await self.read(client), valid)

    async def test_rapid_switch_back_keeps_old_upstream_address_retired(self):
        client = self.client()
        self.send(client, subscribe(0))
        _, old_address = await self.server.next()
        await self.read(client)

        self.proxy.switch(self.alt.endpoint)
        await self.alt.next()
        await self.read(client)
        self.proxy.switch(self.server.endpoint)
        _, current_address = await self.server.next()
        self.assertIn(old_address, self.proxy.retired)
        self.assertNotEqual(current_address, old_address)
        await self.read(client)
        self.server.socket.sendto(wire(b"DSUS", 9, protocol.VERSION, b"\xe9\x03"), old_address)
        with self.assertRaises(TimeoutError):
            await self.read(client, timeout=0.05)

    async def test_malformed_and_oversized_requests_do_not_allocate_clients(self):
        client = self.client()
        self.send(client, b"invalid")
        self.send(client, wire(b"DSUC", CLIENT, 0x110001, bytes(protocol.MAX_PACKET)))
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(self.server.received.get(), 0.05)
        self.assertFalse(self.proxy.clients)

    async def test_client_and_cache_limits_and_idle_cleanup(self):
        self.proxy.stop()
        self.proxy = Proxy(("127.0.0.1", 0), max_clients=1, client_ttl=0.15, cleanup_interval=0.025)
        self.addCleanup(self.proxy.stop)
        self.proxy.start(self.server.endpoint)
        client, other = self.client(), self.client()
        for value in range(MAX_CACHED + 5):
            self.send(client, wire(b"DSUC", CLIENT, protocol.PAD_DATA, b"\x02\0" + value.to_bytes(6, "little")))
        for _ in range(MAX_CACHED + 5):
            await self.server.next()
        self.assertEqual(len(self.proxy.clients[client.getsockname()].cache), MAX_CACHED)
        self.send(other, VERSION)
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(self.server.received.get(), 0.05)
        self.assertEqual(len(self.proxy.clients), 1)
        await asyncio.sleep(0.18)
        self.assertFalse(self.proxy.clients)
        self.send(other, VERSION)
        self.assertEqual((await self.server.next())[0], VERSION)

    async def test_expired_subscriptions_are_not_replayed(self):
        client = self.client()
        self.send(client, subscribe(0))
        await self.server.next()
        await self.read(client)
        cache = self.proxy.clients[client.getsockname()].cache
        key = next(iter(cache))
        cache[key] = (protocol.PAD_DATA, self.loop.time() - 1, subscribe(0))
        self.proxy.switch(self.alt.endpoint)
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(self.alt.received.get(), 0.05)
        self.assertFalse(cache)

    async def test_bind_conflict_and_repeated_cleanup(self):
        address = self.proxy.sock.getsockname()
        contender = Proxy(address)
        self.addCleanup(contender.stop)
        with self.assertRaisesRegex(UserError, "already in use"):
            contender.start(self.alt.endpoint)
        self.proxy.stop()
        for _ in range(3):
            contender.start(self.alt.endpoint)
            self.assertTrue(contender.running)
            contender.stop()
            self.assertFalse(contender.running)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind(address)

    async def test_failed_switch_leaves_old_socket_and_upstream_in_place(self):
        client = self.client()
        self.send(client, VERSION)
        await self.server.next()
        await self.read(client)
        with patch.object(self.proxy, "_open_upstream", side_effect=OSError(errno.ENETUNREACH, "no route")):
            with self.assertRaisesRegex(UserError, "no route"):
                self.proxy.switch(self.alt.endpoint)
        self.assertEqual(self.proxy.upstream, self.server.endpoint)
        self.send(client, VERSION)
        self.assertEqual((await self.server.next())[0], VERSION)
        self.assertEqual(protocol.response(await self.read(client))[0], self.server.identity)

    async def test_health_probe_accepts_legacy_version_and_never_subscribes(self):
        server = MockDSU(CLIENT, padded_version=True)
        self.addCleanup(server.close)
        self.assertTrue(await protocol.probe(server.endpoint, timeout=0.2))
        one, two = await server.next(), await server.next()
        self.assertEqual([protocol.request(item[0])[0] for item in (one, two)],
                         [protocol.VERSION, protocol.PORT_INFO])
        self.assertFalse(self.proxy.clients)

    async def test_health_times_out_on_silent_server(self):
        self.server.silent = True
        self.assertFalse(await protocol.probe(self.server.endpoint, timeout=0.05))
        self.assertIsNone(self.proxy.last_response)
