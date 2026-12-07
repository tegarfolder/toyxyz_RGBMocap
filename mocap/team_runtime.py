"""The light installation for team PCs (install_team.cmd).

It has the app, Blender and FFmpeg, without PyTorch and the AI packages. ExMR
runs on the worker PC through Remote Mode. A full installation is not affected
by this module: every function then behaves like runtime_registry.
"""
import json
from functools import lru_cache
from pathlib import Path

from . import runtime_registry
from .runtime_registry import profile_for

TEAM = 'team'
OMITTED = ('torch', 'timm')
TOOLS = frozenset({'exmr'})
NEEDS_FULL = 'This PC has the team setup without AI packages. Close RGB MoCap and run install.cmd --full to use this here.'
# Steps that only read saved results, or use Blender and FFmpeg.
LOCAL_STAGES = frozenset({'prepare', 'diagnose', 'save_fbx', 'copy_bvh', 'save_blend', 'save_blend_scene', 'save_project',
                          'stream_reference', 'object_fbx', 'camera_reference',
                          'camera_background', 'character'})


def missing_models(names):
    """What the command line says when models are not on this PC."""
    if is_team():
        return 'The command line does not use the worker PC. Reconstruct in the app, then export here.'
    return 'Prepare these models in Model Manager: ' + ', '.join(names)


@lru_cache(maxsize=8)
def _team(root):
    try:
        receipt = json.loads((Path(root) / 'SETUP_RECEIPT.json').read_text(encoding='utf8'))
    except (OSError, ValueError):
        return False
    return isinstance(receipt, dict) and receipt.get('profile') == TEAM


def is_team(root=None):
    if root is None:
        from .paths import ROOT as root
    return _team(str(root))


def check_stage(stage, arguments=()):
    """Explain a step this PC cannot run, instead of failing inside it."""
    if is_team() and (stage not in LOCAL_STAGES or '--rife-interpolation' in arguments):
        raise RuntimeError(NEEDS_FULL)


def activate(root, key, base_root=None):
    if not is_team(root):
        return runtime_registry.activate(root, key, base_root)
    if key not in ('shared', 'gui'):
        raise RuntimeError(NEEDS_FULL)
    spec = runtime_registry.PROFILES[key]
    spec['packages'] = {name: version for name, version in spec['packages'].items() if name not in OMITTED}
    return runtime_registry.activate(root, key, base_root)
