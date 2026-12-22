"""Build blender_addon/rgbmocap_bone_stream.zip and record its hash.

The ZIP holds the add-on source as a package, the license and Get_RGBMoCap.bat,
which the add-on runs on a PC without RGB MoCap. Same input, same bytes.
"""
import hashlib
import json
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / 'blender_addon/rgbmocap_bone_stream.zip'
FILES = (('rgbmocap_bone_stream/__init__.py', 'blender_addon/rgbmocap_bone_stream.py'),
         ('rgbmocap_bone_stream/LICENSE.txt', 'LICENSE'),
         ('rgbmocap_bone_stream/Get_RGBMoCap.bat', 'Get_RGBMoCap.bat'))
RESOURCES = ROOT / 'installer/source-resources.json'


def build():
    with zipfile.ZipFile(OUTPUT, 'w', zipfile.ZIP_DEFLATED, compresslevel=9) as archive:
        for name, source in FILES:
            entry = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            entry.compress_type = zipfile.ZIP_DEFLATED
            entry.create_system = 0
            entry.external_attr = 0o600 << 16
            archive.writestr(entry, (ROOT / source).read_bytes())
    data = OUTPUT.read_bytes()
    text = RESOURCES.read_bytes().decode('utf8')  # Keep its line endings.
    row = next(row for row in json.loads(text)['files'] if row['path'] == OUTPUT.relative_to(ROOT).as_posix())
    for key, value in (('bytes', len(data)), ('sha256', hashlib.sha256(data).hexdigest())):
        old, new = (json.dumps({key: v})[1:-1] for v in (row[key], value))
        assert text.count(old) == 1, f'Unexpected layout in {RESOURCES.name}'
        text = text.replace(old, new)
    RESOURCES.write_bytes(text.encode('utf8'))
    print(f'{OUTPUT.name}: {len(data)} bytes')


if __name__ == '__main__':
    build()
