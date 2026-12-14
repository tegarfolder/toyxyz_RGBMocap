import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mocap.face_capture import belongs  # noqa: E402


class CloseUpTests(unittest.TestCase):
    # A close-up head box like the face test video: the nose sits about 63% down the box.
    head = (637., 20., 1078., 713.)
    other = (131., 77., 519., 636.)

    def test_body_rule_rejects_low_nose(self):
        self.assertFalse(belongs(np.array([861., 457.]), self.head, [self.other], np))

    def test_close_up_accepts_nose_in_box(self):
        self.assertTrue(belongs(np.array([861., 457.]), self.head, [self.other], np, True))

    def test_close_up_rejects_neighbours_face(self):
        self.assertFalse(belongs(np.array([326., 418.]), self.head, [self.other], np, True))

    def test_body_box_unchanged(self):
        body = (100., 100., 300., 700.)
        self.assertTrue(belongs(np.array([200., 150.]), body, [], np))
        self.assertFalse(belongs(np.array([200., 500.]), body, [], np))


if __name__ == '__main__':
    unittest.main()
