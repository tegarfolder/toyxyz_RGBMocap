"""App version and model files that both PCs compare before a job."""
import json
import os

from ..paths import HOME, MODELS, ROOT

CACHE = 'cache/remote/hashes.json'
STAGES = ('people', 'track', 'exmr_preprocess', 'exmr_features', 'exmr', 'export')


def stat(path):
    value = os.stat(path)
    return [value.st_size, value.st_mtime_ns]


def code_files():
    return {path.relative_to(ROOT).as_posix(): path for path in sorted((ROOT / 'mocap').rglob('*.py'))
            if '__pycache__' not in path.parts}


def code():
    """Relative name -> [size, time, sha256] of the whole app package."""
    from ..storage import sha256
    return {name: [*stat(path), sha256(path)] for name, path in code_files().items()}


def _load(path):
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError):
        return {}


def model_hash(model, cache):
    """Use the verified download receipt, or hash once and remember it."""
    from ..storage import sha256
    stamp = stat(model.path)
    receipt = _load(model.path.with_suffix(model.path.suffix + '.receipt.json'))
    if receipt.get('stat') == stamp and isinstance(receipt.get('sha256'), str):
        return receipt['sha256']
    known = cache.get(model.key)
    if not (isinstance(known, list) and known[:2] == stamp):
        cache[model.key] = known = [*stamp, sha256(model.path)]
    return known[2]


def models():
    """Model key -> [size, time, sha256] for the ExMR files present here."""
    from ..models import BY_KEY, STAGE_REQUIREMENTS, ready
    from ..storage import atomic_json
    path = HOME / CACHE
    cache = _load(path)
    before = json.dumps(cache, sort_keys=True)
    found = {}
    for key in sorted({key for stage in STAGES for key in STAGE_REQUIREMENTS.get(stage, ())}):
        model = BY_KEY[key]
        try:
            if ready(model):
                found[key] = [*stat(model.path), model_hash(model, cache)]
        except OSError:
            continue
    if json.dumps(cache, sort_keys=True) != before:
        atomic_json(path, cache)
    return found


def missing_models():
    from ..models import missing
    return list(dict.fromkeys(model.name for stage in STAGES for model in missing(stage)))


def compare(mine, theirs):
    """Names of app files that differ. Results need the same code on both PCs."""
    return sorted(name for name in {*mine, *theirs}
                  if name not in mine or name not in theirs or mine[name][2] != theirs[name][2])


def stamp_pairs(mine, theirs):
    """Match identical files by content, as (pairs, earlier) for files.Stamps.

    A team PC without models records the first worker's times. A replacement
    worker with the same files is then recognised, and saved results stay valid.
    Times recorded earlier, before a model was added or removed here, follow along.
    """
    from ..storage import atomic_json
    path = HOME / 'cache/remote/worker_files.json'
    remembered = _load(path)
    changed = False
    pairs, earlier = [], []
    for name, (size, time, digest) in theirs.items():
        local = mine.get(name)
        if local is not None and local[2] != digest:
            continue
        if name.endswith('.py'):
            pairs.append((local[:2], [size, time]))
            continue
        known = remembered.get(digest)
        known = [item for item in known if isinstance(item, list) and len(item) == 2 and item[0] == size] if isinstance(known, list) else []
        use = local[:2] if local is not None else known[0] if known else [size, time]
        order = [use, *[item for item in known if item != use]][:8]
        pairs.append((use, [size, time]))
        earlier += [(use, item) for item in order[1:]]
        if order != known:
            remembered[digest] = order
            changed = True
    if changed:
        atomic_json(path, remembered)
    return pairs, earlier


def body_assets():
    return MODELS / 'body_models/smplx'


def storage():
    return HOME / 'cache/remote/projects'


def gpu_name():
    import subprocess
    try:
        result = subprocess.run(['nvidia-smi', '--query-gpu=name', '--format=csv,noheader'], capture_output=True,
                                text=True, timeout=10, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        return result.stdout.strip().splitlines()[0][:80]
    except (OSError, subprocess.SubprocessError, IndexError):
        return ''
