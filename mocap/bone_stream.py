"""Local, latest-frame transport for offline Blender bone streaming."""
from hashlib import sha256
from bisect import bisect_right
import json
from queue import Empty, Full, Queue
from select import select
import socket
import struct
from threading import Event, Thread

import numpy as np

from .export_options import align_auto_floor


PORT = 49168
LIMIT = 1024 * 1024
MAX_ACTORS = 128
MAX_BAKE_FRAMES = 36000
# ARKit order of mocap.face_data.CHANNELS; kept here so the transport needs no face imports.
FACE_CHANNELS = tuple('''
browDownLeft browDownRight browInnerUp browOuterUpLeft browOuterUpRight cheekPuff cheekSquintLeft
cheekSquintRight eyeBlinkLeft eyeBlinkRight eyeLookDownLeft eyeLookDownRight eyeLookInLeft eyeLookInRight
eyeLookOutLeft eyeLookOutRight eyeLookUpLeft eyeLookUpRight eyeSquintLeft eyeSquintRight eyeWideLeft
eyeWideRight jawForward jawLeft jawOpen jawRight mouthClose mouthDimpleLeft mouthDimpleRight
mouthFrownLeft mouthFrownRight mouthFunnel mouthLeft mouthLowerDownLeft mouthLowerDownRight
mouthPressLeft mouthPressRight mouthPucker mouthRight mouthRollLower mouthRollUpper mouthShrugLower
mouthShrugUpper mouthSmileLeft mouthSmileRight mouthStretchLeft mouthStretchRight mouthUpperUpLeft
mouthUpperUpRight noseSneerLeft noseSneerRight tongueOut'''.split())
FACE_VALUES = struct.Struct(f'<{len(FACE_CHANNELS)}f')
Y_TO_Z = np.array(((1, 0, 0), (0, 0, -1), (0, 1, 0)), dtype=np.float32)


class StreamRig:
    def __init__(self, names, parents, heads, bind, display, lengths, floor=None):
        rest = Y_TO_Z @ np.concatenate((bind, heads[..., None]), axis=-1)
        self.display = np.asarray(display, dtype=np.float32)
        self.floor = floor
        self.bones = [
            [name, int(parent), matrix.ravel().tolist(), float(length)]
            for name, parent, matrix, length in zip(names, parents, rest, lengths)
        ]
        raw = json.dumps(self.bones, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
        self.key = sha256(raw.encode('utf-8')).hexdigest()

    @classmethod
    def mixamo(cls, names, asset, floor=None):
        parents, heads, bind, display, tips = (asset[key] for key in (
            'parents', 'fbx_rest', 'fbx_rest_frames', 'fbx_display_frames', 'fbx_tip_local'))
        lengths = np.linalg.norm(tips, axis=1)
        for index in range(len(names)):
            children = heads[parents == index]
            if len(children):
                lengths[index] = np.linalg.norm(children.mean(axis=0) - heads[index])
        return cls(names, parents, heads, bind, display, np.maximum(lengths, .01), floor=floor)

    @classmethod
    def soma(cls, asset):
        from .bone_overlay import reference_frame

        names, parents = asset['names'].tolist(), asset['parents']
        heads, native = asset['rest'][:, :3, 3], asset['rest'][:, :3, :3]
        directions = asset['ends'].copy()
        for index, name in enumerate(names):
            children = np.flatnonzero(parents == index)
            if len(children):
                preferred = {'Hips': 'Spine1', 'Head': 'HeadEnd'}.get(name)
                child = names.index(preferred) if preferred in names else -1
                tail = heads[child] if child in children else heads[children].mean(axis=0)
                directions[index] = tail - heads[index]
        directions[np.linalg.norm(directions, axis=1) < .001] = (0., .02, 0.)
        bind = np.stack([reference_frame(direction) for direction in directions])
        return cls(names, parents, heads, bind, native.transpose(0, 2, 1) @ bind,
                   np.linalg.norm(directions, axis=1))

    def pose(self, world, transform):
        transform = align_auto_floor(transform, self.floor)
        pose = world[:, :3, :4].copy()
        pose[:, :, :3] = pose[:, :, :3] @ self.display
        if transform is not None:
            pose = transform[:3, :3] @ pose
            pose[:, :, 3] += transform[:3, 3]
        return (Y_TO_Z @ pose).astype('<f4', copy=False).tobytes()


def packet(tag, payload):
    size = len(payload) + 1
    if size > LIMIT:
        raise ValueError('Bone stream packet exceeds the size limit.')
    return struct.pack('<I', size) + tag + payload


def face_bytes(values):
    values = np.asarray(values, dtype=np.float32)
    if values.shape != (len(FACE_CHANNELS),) or not np.isfinite(values).all():
        raise ValueError('Invalid face values.')
    return FACE_VALUES.pack(*np.clip(values, 0., 1.).tolist())


NEUTRAL_FACE = bytes(FACE_VALUES.size)


def face_packet(sequence, actors, faces, slots):
    """Face values for the snapshot with the same sequence, sent just before it.
    People without face data at this frame are left out and go neutral in Blender."""
    entries = [struct.pack('<I', slots[actor]) + face_bytes(faces[actor]['values'])
               for actor, *_ in actors if actor in faces]
    return packet(b'E', struct.pack('<QH', sequence, len(entries)) + b''.join(entries))


def bake_packets(plan, stopping, face=False):
    """Read recorded frames in bounded chunks on the sender thread.

    With face, each frame also carries the face values of its take (neutral where
    the take has no face data), matching the face=1 rig declaration."""
    if isinstance(plan, str):
        yield packet(b'F', plan.encode('utf-8'))
        return
    actor, key, fps, origin, count, spans, starts, preferred = plan
    current_source = frames = None
    current_span = face_values = None
    block = []
    header = dict(actor=actor, rig=key, fps=fps, frames=count)
    if face:
        header['face'] = len(FACE_CHANNELS)
    yield packet(b'H', json.dumps(header).encode('utf-8'))
    for index in range(count):
        if stopping.is_set():
            return
        seconds = origin + index / fps
        slot = bisect_right(starts, seconds + 1e-7) - 1
        span = spans[slot] if slot >= 0 and seconds < spans[slot][1] - 1e-7 else None
        if preferred and preferred[0] - 1e-7 <= seconds < preferred[1] - 1e-7:
            span = preferred
        if span is None:
            continue
        start, rate, source, rig, transform = span[2:7]
        if source is not current_source:
            frames = source if isinstance(source, np.ndarray) else np.load(
                source, mmap_mode='r', allow_pickle=False)
            current_source = source
        if face and span is not current_span:
            # Held samples for the whole take, as in the live stream and the Unreal bake.
            take_face = span[7] if len(span) > 7 else None
            face_values = take_face.samples(len(frames)) if take_face is not None else None
            current_span = span
        frame = int(np.floor((seconds - start) * rate + 1e-6))
        if 0 <= frame < len(frames):
            block.extend((struct.pack('<I', index), rig.pose(frames[frame], transform)))
            if face:
                block.append(face_bytes(face_values[frame]) if face_values is not None else NEUTRAL_FACE)
        if len(block) >= 16:
            yield packet(b'D', b''.join(block))
            block.clear()
    if block:
        yield packet(b'D', b''.join(block))
    yield packet(b'Z', b'\x01')


class BoneStream:
    def __init__(self, port=PORT):
        self.listener = socket.socket()
        try:
            self.listener.bind(('127.0.0.1', port))
            self.port = self.listener.getsockname()[1]
            self.listener.listen(1)
            self.listener.settimeout(.1)
        except OSError:
            self.listener.close()
            raise
        self.latest = (), None, None, None
        self.changed = Event()
        self.stopping = Event()
        self.connected = False
        self.errors = Queue(maxsize=1)
        self.commands = Queue(maxsize=8)
        self.bake_reply = None
        self.connection = 0
        self.thread = Thread(target=self._serve, name='Blender bone stream', daemon=True)
        self.thread.start()

    def publish(self, actors, selected, *, faces=None, fps=None):
        """faces=None streams bones only; a dict (actor -> {'values': 52 floats}) offers face."""
        self.latest = actors, selected, fps, faces
        self.changed.set()

    def error(self):
        try:
            return self.errors.get_nowait()
        except Empty:
            return None

    def close(self):
        self.stopping.set()
        self.changed.set()
        self.listener.close()
        self.thread.join(timeout=.4)

    def _serve(self):
        while not self.stopping.is_set():
            try:
                client, _ = self.listener.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with client:
                client.settimeout(.2)
                client.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                self.connection += 1
                self.bake_reply = None
                self.connected = True
                try:
                    self._send(client)
                except OSError:
                    pass
                except (ValueError, struct.error) as error:
                    try:
                        self.errors.put_nowait(str(error))
                    except Full:
                        pass
                finally:
                    self.connected = False

    def _send(self, client):
        known = {}
        sequence = 0
        last = None
        incoming = bytearray()
        baking = None
        include_selection = False
        include_face = False
        while not self.stopping.is_set():
            self.changed.clear()
            snapshot = self.latest
            if snapshot is not last:
                actors, selected, fps, faces = snapshot
                # Drop declarations for inactive actors. A returning actor can
                # declare its rig again and Blender resolves its persistent ID.
                known = {actor: known[actor] for actor, *_ in actors if actor in known}
                parts = [struct.pack('<QH', sequence, len(actors))]
                for actor, name, rig, frame, world, transform in actors:
                    entry = (name, rig.key, fps, faces is not None)
                    if actor not in known or known[actor][0] != entry:
                        occupied = {slot for _, slot in known.values()}
                        slot = known[actor][1] if actor in known else next(
                            index for index in range(1, MAX_ACTORS + 1) if index not in occupied)
                        schema = dict(version=2, actor=actor, name=name, slot=slot, bones=rig.bones,
                                      bake=1, selection=1)
                        if fps is not None:
                            schema['fps_num'], schema['fps_den'] = fps.numerator, fps.denominator
                        if faces is not None:
                            # Blender opts in with W before any E packet or face bake data is sent.
                            schema['face'] = 1
                            schema['face_channels'] = FACE_CHANNELS
                        client.sendall(packet(b'R', json.dumps(schema, ensure_ascii=False,
                                                               separators=(',', ':')).encode('utf-8')))
                        known[actor] = entry, slot
                    parts.extend((struct.pack('<II', known[actor][1], frame), rig.pose(world, transform)))
                if include_face and faces is not None:
                    client.sendall(face_packet(sequence, actors, faces,
                                               {actor: slot for actor, (_, slot) in known.items()}))
                if include_selection and selected is not None:
                    # Selection is independent of the poses present at this time.
                    parts.append(struct.pack('<H', len(selected)))
                    parts.extend(bytes.fromhex(actor) for actor in selected)
                client.sendall(packet(b'S', b''.join(parts)))
                last = snapshot
                sequence += 1
            reply = self.bake_reply
            if reply is not None:
                self.bake_reply = None
                connection, plan = reply
                if connection == self.connection:
                    baking = bake_packets(plan, self.stopping,
                                          face=include_face and self.latest[3] is not None)
            if baking is not None:
                try:
                    chunk = next(baking, None)
                except (ValueError, OSError) as error:
                    chunk = packet(b'F', str(error).encode('utf-8'))
                    baking = None
                if chunk is None:
                    baking = None
                else:
                    client.settimeout(1.5)
                    client.sendall(chunk)
                    client.settimeout(.2)
            if select([client], [], [], 0)[0]:
                data = client.recv(4096)
                if not data:
                    return
                incoming.extend(data)
                while incoming:
                    kind = incoming[0]
                    if kind == ord('V'):
                        if not include_selection:
                            include_selection = True
                            last = None
                        del incoming[0]
                        continue
                    if kind == ord('W'):
                        if not include_face:
                            include_face = True
                            last = None
                        del incoming[0]
                        continue
                    if kind not in (ord('B'), ord('A')):
                        return
                    size = 65 if kind == ord('B') else 33
                    if len(incoming) < size:
                        break
                    if kind == ord('B') and not include_selection:
                        include_selection = True
                        last = None
                    try:
                        self.commands.put_nowait((self.connection, kind, incoming[1:33].hex(),
                                                   incoming[33:size].hex()))
                    except Full:
                        return
                    del incoming[:size]
            if baking is None:
                self.changed.wait(.06)
