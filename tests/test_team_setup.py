"""The light installation for team PCs, and reading results without PyTorch."""
import importlib.util
import json
import pickle
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tools'))

from mocap import runtime_registry, saved_motion, team_runtime
from mocap.remote import settings
import team_install


class SetupKind(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        (self.root / '.setup').mkdir()

    def receipt(self, text):
        (self.root / 'SETUP_RECEIPT.json').write_text(text, encoding='utf8')

    def test_first_setup(self):
        self.assertEqual(team_install.choose(self.root, False, False), 'full')
        self.assertEqual(team_install.choose(self.root, True, False), 'team')

    def test_stopped_team_setup_continues_as_team(self):
        pending = self.root / team_install.PENDING
        pending.write_text('Run install_team.cmd to complete or retry.\n', encoding='utf8')
        self.assertEqual(team_install.choose(self.root, False, False), 'team')
        self.assertEqual(team_install.choose(self.root, False, True), 'full')
        pending.write_text('Run install.cmd to complete or retry.\n', encoding='utf8')
        self.assertEqual(team_install.choose(self.root, False, False), 'full')

    def test_update_keeps_the_installed_kind(self):
        self.receipt('{"profile": "team"}')
        self.assertEqual(team_install.choose(self.root, False, False), 'team')
        self.assertEqual(team_install.choose(self.root, False, True), 'full')
        self.receipt('{"schema": 1}')  # Receipts of existing full installations have no kind.
        self.assertEqual(team_install.choose(self.root, False, False), 'full')

    def test_full_installation_is_not_reduced(self):
        self.receipt('{"schema": 1}')
        with self.assertRaisesRegex(RuntimeError, 'already has the full installation'):
            team_install.choose(self.root, True, False)
        self.receipt('damaged')
        with self.assertRaisesRegex(RuntimeError, 'damaged'):
            team_install.choose(self.root, False, False)
        self.assertEqual(team_install.choose(self.root, True, False), 'team')
        (self.root / 'runtime_exmr').mkdir()
        with self.assertRaisesRegex(RuntimeError, 'already has the full installation'):
            team_install.choose(self.root, True, False)

    def test_team_lock_is_a_small_subset(self):
        full = json.loads((ROOT / 'installer/runtime-lock.json').read_text(encoding='utf8'))
        team = team_install.team_lock(ROOT, full)
        self.assertEqual([group['key'] for group in team['groups']], ['shared', 'gui'])
        for group in team['groups']:
            pinned = next(other for other in full['groups'] if other['key'] == group['key'])['packages']
            self.assertTrue(all(package in pinned for package in group['packages']))
            self.assertFalse({'torch', 'torchvision', 'timm'} & {package['name'] for package in group['packages']})
        self.assertLess(team['download_bytes'], 400_000_000)
        self.assertNotEqual(team['id'], full['id'])
        self.assertEqual(tuple(team['groups'][0]['omitted']), team_runtime.OMITTED)


class TeamPC(unittest.TestCase):
    def test_unavailable_steps_are_explained(self):
        with mock.patch.object(team_runtime, 'is_team', return_value=True):
            for stage in ('people', 'exmr', 'gvhmr', 'correct', 'export', 'face_track', 'download'):
                with self.assertRaisesRegex(RuntimeError, 'install.cmd --full'):
                    team_runtime.check_stage(stage)
            with self.assertRaises(RuntimeError):
                team_runtime.check_stage('prepare', ['--rife-interpolation'])
            for stage in team_runtime.LOCAL_STAGES:
                team_runtime.check_stage(stage)
        with mock.patch.object(team_runtime, 'is_team', return_value=False):
            team_runtime.check_stage('gvhmr')

    def test_no_step_is_left_without_a_place(self):
        self.assertFalse(team_runtime.LOCAL_STAGES & settings.WORKER_STAGES)

    def test_always_uses_the_worker(self):
        with mock.patch.object(team_runtime, 'is_team', return_value=True):
            self.assertEqual(settings.normalize({'mode': 'backend'})['mode'], settings.REMOTE)
            self.assertEqual(settings.normalize(None)['mode'], settings.REMOTE)
        with mock.patch.object(team_runtime, 'is_team', return_value=False):
            self.assertEqual(settings.normalize(None)['mode'], settings.OFF)

    def test_only_a_team_receipt_counts(self):
        with tempfile.TemporaryDirectory() as folder:
            for index, (text, expected) in enumerate((('{"profile": "team"}', True), ('{}', False), ('[]', False), ('x', False))):
                root = Path(folder) / str(index)
                root.mkdir()
                (root / 'SETUP_RECEIPT.json').write_text(text, encoding='utf8')
                self.assertIs(team_runtime.is_team(root), expected)

    def test_activation_expects_no_ai_packages(self):
        profiles = {key: dict(value) for key, value in runtime_registry.PROFILES.items()}
        with mock.patch.object(runtime_registry, 'PROFILES', profiles), \
                mock.patch.object(team_runtime, 'is_team', return_value=True), \
                mock.patch.object(runtime_registry, 'activate', side_effect=lambda root, key, base: profiles[key]['packages']):
            self.assertEqual(set(team_runtime.activate(ROOT, 'gui')), {'numpy', 'scipy'})
            with self.assertRaisesRegex(RuntimeError, 'install.cmd --full'):
                team_runtime.activate(ROOT, 'exmr')


class SavedResults(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / 'result.pt'

    @unittest.skipUnless(importlib.util.find_spec('torch'), 'needs PyTorch')
    def test_same_arrays_as_pytorch(self):
        import torch
        base = torch.arange(24, dtype=torch.float32).reshape(4, 6)
        value = dict(a=base, part=base[1:3, ::2], turned=base.T, whole=torch.tensor(5), empty=torch.zeros(0, 3),
                     flags=torch.tensor([True, False]), half=base.half(), number=3, text='exmr', none=None,
                     nested={'list': [base[0], (1, 2)]}, array=np.arange(3.), scalar=np.float64(2.5))
        torch.save(value, self.path)
        read = saved_motion.read_archive(self.path)
        self.assertEqual(list(read), list(value))
        for name in ('a', 'part', 'turned', 'whole', 'empty', 'flags', 'half'):
            expected = value[name].numpy()
            self.assertEqual(read[name].numpy().dtype, expected.dtype)
            np.testing.assert_array_equal(read[name].numpy(), expected)
        np.testing.assert_array_equal(read['nested']['list'][0], base[0].numpy())
        np.testing.assert_array_equal(read['array'], value['array'])
        self.assertEqual((read['number'], read['text'], read['none'], read['scalar']), (3, 'exmr', None, 2.5))

    def test_code_in_a_result_does_not_run(self):
        class Unsafe:
            def __reduce__(self):
                return print, ('this must not run',)
        with zipfile.ZipFile(self.path, 'w') as archive:
            archive.writestr('result/data.pkl', pickle.dumps(Unsafe(), 2))
        with self.assertRaisesRegex(ValueError, 'Unsupported value'):
            saved_motion.read_archive(self.path)

    def test_array_outside_its_data_is_refused(self):
        storage = np.arange(6, dtype='f4')
        for offset, size, stride in ((0, (7,), (1,)), (4, (3,), (1,)), (-1, (2,), (1,)), (0, (2, 3), (4, 1)), (0, (2,), (-1,))):
            with self.assertRaises(ValueError):
                saved_motion._tensor(storage, offset, size, stride)

    def preview(self, count=40, frames=30):
        from scipy.spatial.transform import Rotation
        random = np.random.default_rng(3)
        template, shapes = random.normal(size=(count, 3)), random.normal(size=(20, count, 3)) * .01
        weights = random.random((count, 55))
        packed = np.concatenate([part.reshape(-1) for part in (template, shapes, np.zeros((486, count * 3)), weights)]).astype('f4')
        neutral = random.normal(size=(22, 3))
        bones = np.tile(np.eye(4), (frames, 55, 1, 1))
        bones[..., :3, :3] = Rotation.random(frames * 55, random_state=4).as_matrix().reshape(frames, 55, 3, 3)
        bones[..., :3, 3] = random.normal(size=(frames, 55, 3))
        move = random.normal(size=(frames, 3))
        joints = np.einsum('tjab,jb->tja', bones[:, :22, :3, :3], neutral) + bones[:, :22, :3, 3] + move[:, None]
        rows = np.concatenate((bones.reshape(frames, -1), np.zeros((frames, 506)), move), 1).astype('f4')
        betas = random.normal(size=10)
        return (dict(packed=packed, vertex_count=count), rows, joints.astype('f4'), betas,
                template + np.einsum('kvc,k->vc', shapes[:10], betas), neutral, weights)

    def test_neutral_body_from_a_preview(self):
        asset, rows, joints, betas, *expected = self.preview()
        for value, wanted in zip(saved_motion.body_from_preview(asset, rows, joints, betas), expected):
            np.testing.assert_allclose(value, wanted, atol=2e-6)

    def test_preview_of_another_motion_is_refused(self):
        asset, rows, joints, betas, *_ = self.preview()
        with self.assertRaisesRegex(ValueError, 'Prepare Preview'):
            saved_motion.body_from_preview(asset, rows, joints[::-1].copy(), betas)
        with self.assertRaisesRegex(ValueError, 'Prepare Preview'):
            saved_motion.body_from_preview(asset, rows, joints[:-1], betas)


if __name__ == '__main__':
    unittest.main()
