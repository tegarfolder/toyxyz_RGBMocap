"""Read saved motion results on a PC without PyTorch or the body model.

A team PC receives finished results from the worker PC. Local steps such as
character retargeting only read a few arrays from them.
"""
import collections
import io
import pickle
import zipfile
from importlib.util import find_spec

import numpy as np

STORAGES = {'DoubleStorage': 'f8', 'FloatStorage': 'f4', 'HalfStorage': 'f2', 'LongStorage': 'i8', 'IntStorage': 'i4',
            'ShortStorage': 'i2', 'CharStorage': 'i1', 'ByteStorage': 'u1', 'BoolStorage': '?'}


def load_results(path, *, threads=1, weights_only=False, mmap=False):
    """torch.load(map_location='cpu'), or the same arrays without PyTorch."""
    if find_spec('torch') is None:
        return read_archive(path)
    import torch
    torch.set_num_threads(threads)
    return torch.load(path, map_location='cpu', weights_only=weights_only, mmap=mmap)


class Tensor(np.ndarray):
    """An array that answers to the one tensor method the readers use."""

    def numpy(self):
        return np.asarray(self)


def _tensor(storage, offset, size, stride, *_):
    size, stride = tuple(map(int, size)), tuple(map(int, stride))
    if len(size) != len(stride) or offset < 0 or min((*size, *stride, 0)) < 0:
        raise ValueError('Invalid array in a saved motion result.')
    if 0 in size:
        return np.empty(size, storage.dtype).view(Tensor)
    if offset + sum((n - 1) * step for n, step in zip(size, stride)) >= len(storage):
        raise ValueError('Incomplete array in a saved motion result.')
    view = np.lib.stride_tricks.as_strided(storage[offset:], size, [step * storage.itemsize for step in stride], writeable=False)
    return view.copy().view(Tensor)


class _Reader(pickle.Unpickler):
    """Builds plain values and arrays only; a result file cannot run other code."""

    def __init__(self, stream, storage):
        super().__init__(stream)
        self.persistent_load = storage

    def find_class(self, module, name):
        if module == 'collections' and name == 'OrderedDict':
            return collections.OrderedDict
        if module == 'torch' and name == 'Size':
            return tuple
        if module == 'torch' and name in STORAGES:
            return np.dtype(STORAGES[name])
        if module == 'torch._utils' and name == '_rebuild_tensor_v2':
            return _tensor
        if module == 'torch._utils' and name == '_rebuild_parameter':
            return lambda data, *_: data
        if module == 'numpy' and name in ('dtype', 'ndarray'):
            return getattr(np, name)
        if module in ('numpy.core.multiarray', 'numpy._core.multiarray') and name in ('scalar', '_reconstruct'):
            from numpy.core import multiarray
            return getattr(multiarray, name)
        if module == '_codecs' and name == 'encode':
            from _codecs import encode
            return encode
        raise ValueError(f'Unsupported value in a saved motion result: {module}.{name}')


def read_archive(path):
    with zipfile.ZipFile(path) as archive:
        pickled = next((name for name in archive.namelist() if name.endswith('/data.pkl')), None)
        if pickled is None:
            raise ValueError('Unsupported saved motion result: ' + str(path))
        folder = pickled[:-len('data.pkl')]
        if folder + 'byteorder' in archive.namelist() and archive.read(folder + 'byteorder') != b'little':
            raise ValueError('Unsupported saved motion result: ' + str(path))
        storages = {}

        def storage(identity):
            kind, dtype, key, _location, count = identity
            if kind != 'storage' or not isinstance(dtype, np.dtype):
                raise ValueError('Unsupported saved motion result: ' + str(path))
            if key not in storages:
                storages[key] = np.frombuffer(archive.read(f'{folder}data/{key}'), dtype)
                if len(storages[key]) < count:
                    raise ValueError('Incomplete saved motion result: ' + str(path))
            return storages[key]

        return _Reader(io.BytesIO(archive.read(pickled)), storage).load()


def body_from_preview(asset, frames, joints, betas):
    """Rebuild the neutral body from a saved SMPL-X preview.

    The surface file that came with the preview holds the body surface. The
    preview moves each joint by its bone, so the same movement backwards gives
    the joints of the neutral pose. Returns vertices, 22 joints and weights.
    """
    count = int(asset['vertex_count'])
    packed = asset['packed']
    template = packed[:count * 3].reshape(count, 3).astype(float)
    shapes = packed[count * 3:count * 3 * 11].reshape(10, count, 3).astype(float)
    betas = np.asarray(betas, float).reshape(-1)[:10]
    vertices = template + np.einsum('kvc,k->vc', shapes[:len(betas)], betas)
    weights = packed[-count * 55:].reshape(count, 55).astype(float)
    if len(frames) != len(joints):
        raise ValueError('The saved preview is incomplete. Use Prepare Preview.')
    chosen = np.unique(np.linspace(0, len(frames) - 1, min(64, len(frames))).astype(int))
    bones = np.array(frames[chosen, :880], float).reshape(-1, 55, 4, 4)[:, :22]
    position = np.asarray(joints[chosen, :22], float) - np.array(frames[chosen, -3:], float)[:, None]
    neutral = np.einsum('tjba,tjb->tja', bones[..., :3, :3], position - bones[..., :3, 3])
    joint = np.median(neutral, axis=0)
    if not np.isfinite(neutral).all() or np.abs(neutral - joint).max() > 1e-3:
        raise ValueError('The saved preview does not match this motion. Use Prepare Preview.')
    return vertices, joint, weights
