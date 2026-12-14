"""Blender face stream protocol checks without Blender, projects or model data."""
import json
import socket
import struct
import threading
import time
import unittest

import numpy as np

from mocap.bone_stream import (BoneStream, FACE_CHANNELS, NEUTRAL_FACE, bake_packets,
                               face_bytes, face_packet)


class FakeRig:
    key = 'k' * 64
    bones = [['Hips', -1, [1, 0, 0, 0, 0, 1, 0, 0, 0, 0, 1, 0], .1]]

    def pose(self, world, transform):
        return struct.pack('<12f', *range(12))


class FakeFace:
    def __init__(self, values):
        self.values = values

    def samples(self, count):
        return self.values[:count]


def read_packets(client, seconds):
    """Packets that arrive within the time limit, as (tag, payload)."""
    data, packets = bytearray(), []
    end = time.monotonic() + seconds
    client.settimeout(.05)
    while time.monotonic() < end:
        try:
            chunk = client.recv(65536)
        except TimeoutError:
            continue
        if not chunk:
            break
        data.extend(chunk)
        while len(data) >= 4:
            size, = struct.unpack_from('<I', data)
            if len(data) < size + 4:
                break
            packets.append((chr(data[4]), bytes(data[5:size + 4])))
            del data[:size + 4]
    return packets


class FaceChannelTests(unittest.TestCase):
    def test_transport_uses_the_face_archive_channel_order(self):
        from mocap.face_data import CHANNELS
        self.assertEqual(list(FACE_CHANNELS), list(CHANNELS))

    def test_face_values_are_clipped_and_checked(self):
        values = np.linspace(-.5, 1.5, len(FACE_CHANNELS))
        packed = struct.unpack(f'<{len(FACE_CHANNELS)}f', face_bytes(values))
        self.assertEqual((min(packed), max(packed)), (0., 1.))
        with self.assertRaises(ValueError):
            face_bytes([0.] * 51)
        with self.assertRaises(ValueError):
            face_bytes([float('nan')] * len(FACE_CHANNELS))

    def test_face_packet_lists_only_people_with_face_data(self):
        actors = [('a' * 64, 'Person 1', None, 0, None, None), ('b' * 64, 'Person 2', None, 0, None, None)]
        faces = {'b' * 64: {'values': [.25] * len(FACE_CHANNELS)}}
        tag_payload = face_packet(7, actors, faces, {'a' * 64: 1, 'b' * 64: 2})[4:]
        self.assertEqual(tag_payload[:1], b'E')
        sequence, count = struct.unpack_from('<QH', tag_payload, 1)
        slot, = struct.unpack_from('<I', tag_payload, 11)
        self.assertEqual((sequence, count, slot), (7, 1, 2))
        self.assertEqual(len(tag_payload), 1 + 10 + 4 + 4 * len(FACE_CHANNELS))


class BakeFaceTests(unittest.TestCase):
    def plan(self, face):
        frames = np.zeros((4, 1, 4, 4), dtype=np.float32)
        span = (0., 4., 0., 1., frames, FakeRig(), None, face)
        return 'a' * 64, FakeRig.key, 1., 0., 4, [span], [0.], None

    def frames(self, packets, face):
        size = 4 + 48 + (4 * len(FACE_CHANNELS) if face else 0)
        data = b''.join(packet[5:] for packet in packets if packet[4:5] == b'D')
        self.assertEqual(len(data) % size, 0)
        return [data[offset:offset + size] for offset in range(0, len(data), size)]

    def test_bake_without_face_keeps_the_original_layout(self):
        packets = list(bake_packets(self.plan(None), threading.Event()))
        self.assertNotIn('face', json.loads(packets[0][5:]))
        self.assertEqual(len(self.frames(packets, False)), 4)

    def test_bake_with_face_appends_values_or_neutral(self):
        values = np.full((4, len(FACE_CHANNELS)), .5, dtype=np.float32)
        packets = list(bake_packets(self.plan(FakeFace(values)), threading.Event(), face=True))
        self.assertEqual(json.loads(packets[0][5:])['face'], len(FACE_CHANNELS))
        frames = self.frames(packets, True)
        self.assertEqual(len(frames), 4)
        self.assertEqual(struct.unpack_from('<f', frames[2], 52)[0], .5)
        neutral = self.frames(list(bake_packets(self.plan(None), threading.Event(), face=True)), True)
        self.assertTrue(all(frame[52:] == NEUTRAL_FACE for frame in neutral))


class HandshakeTests(unittest.TestCase):
    def setUp(self):
        self.sender = BoneStream(0)
        self.client = socket.create_connection(('127.0.0.1', self.sender.port), timeout=1)
        deadline = time.monotonic() + 2
        while not self.sender.connected and time.monotonic() < deadline:
            time.sleep(.01)

    def tearDown(self):
        self.client.close()
        self.sender.close()

    def publish(self, faces, frame=0):
        actors = (('a' * 64, 'Person 1', FakeRig(), frame, None, None),)
        self.sender.publish(actors, ('a' * 64,), faces=faces)

    def test_face_is_offered_and_sent_only_after_blender_asks(self):
        faces = {'a' * 64: {'values': [.75] * len(FACE_CHANNELS)}}
        self.publish(faces)
        packets = read_packets(self.client, .4)
        schema = json.loads(next(payload for tag, payload in packets if tag == 'R'))
        self.assertEqual((schema['face'], schema['face_channels']), (1, list(FACE_CHANNELS)))
        self.assertNotIn('E', [tag for tag, _ in packets])  # an add-on that never asks gets bones only
        self.client.sendall(b'VW')
        packets = read_packets(self.client, .4)
        tags = [tag for tag, _ in packets]
        self.assertIn('E', tags)
        self.assertEqual(tags[tags.index('E') + 1], 'S')  # face values come just before their snapshot
        face = packets[tags.index('E')][1]
        snapshot = packets[tags.index('E') + 1][1]
        self.assertEqual(face[:8], snapshot[:8])  # same sequence
        self.assertAlmostEqual(struct.unpack_from('<f', face, 14)[0], .75)

    def test_bones_only_stream_declares_no_face(self):
        self.publish(None)
        packets = read_packets(self.client, .3)
        schema = json.loads(next(payload for tag, payload in packets if tag == 'R'))
        self.assertNotIn('face', schema)
        self.client.sendall(b'W')
        self.publish(None, frame=1)
        self.assertNotIn('E', [tag for tag, _ in read_packets(self.client, .3)])

    def test_turning_face_on_declares_the_rig_again(self):
        self.publish(None)
        read_packets(self.client, .3)
        self.publish({}, frame=1)
        schemas = [json.loads(payload) for tag, payload in read_packets(self.client, .3) if tag == 'R']
        self.assertEqual([schema.get('face') for schema in schemas], [1])


if __name__ == '__main__':
    unittest.main()
