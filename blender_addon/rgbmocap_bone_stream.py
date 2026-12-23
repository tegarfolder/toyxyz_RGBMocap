"""RGB MoCap Bone Stream receiver and retargeter for Blender.

Bone Stream: receives the RGB MoCap bone stream and bakes each person into an Action.
Face: optional ARKit face values on each stream armature, linked to a character's shape keys.
Retarget: retargets a baked "Person N" armature onto a Reallusion CC3/CC4, Mixamo, Mixamo Rig or Rigify rig.
Both live in View3D > Sidebar > RGB MoCap. On a PC without RGB MoCap, the sidebar
offers to download and install it.
"""

bl_info = {
    'name': 'RGB MoCap Bone Stream', 'blender': (4, 5, 0),
    'version': (1, 13, 0), 'category': 'Animation',
    'location': 'View3D > Sidebar > RGB MoCap',
    'description': 'Receive and bake the RGB MoCap bone and face stream, then retarget it to CC3/CC4, Mixamo, Mixamo Rig or Rigify rigs',
}

from hashlib import sha256
from array import array
import json
import math
import os
import re
import socket
import struct
import sys
import time

import bpy
from bpy.app.handlers import persistent
from bpy.props import (BoolProperty, EnumProperty, FloatProperty, IntProperty,
                       PointerProperty, StringProperty)
from bpy.types import AddonPreferences, Operator, Panel, PropertyGroup
from mathutils import Euler, Matrix, Quaternion, Vector

PORT = 49168
LIMIT = 1024 * 1024
SNAPSHOT = struct.Struct('<QH')
ACTOR_FRAME = struct.Struct('<II')
SELECTION_COUNT = struct.Struct('<H')
ACTOR_ID_BYTES = 32
MAX_ACTORS = 128
MAX_BAKE_FRAMES = 36000
COLLECTION = 'RGB MoCap Stream'
OWNER = 'rgbmocap_bone_stream'
SKELETON = 'rgbmocap_stream_skeleton'
ACTOR = 'rgbmocap_stream_actor'
BONE_INDEX = 'rgbmocap_stream_bone_index'
REGISTRY_PREFIX = 'stream_rig_'
FACE_CHANNELS = 'rgbmocap_face_channels'
FACE_VARIABLE = 'rgbmocap_face'
FACE_NAME = re.compile(r'[A-Za-z][A-Za-z0-9_]{0,62}')
MAX_FACE_CHANNELS = 64


def managed_collection(scene):
    return next((c for c in scene.collection.children if c.get(OWNER)), None)


def registry_key(actor, skeleton):
    return REGISTRY_PREFIX + sha256(f'{actor}/{skeleton}'.encode('utf-8')).hexdigest()[:48]


def tagged_rigs(scene):
    return [obj for obj in scene.objects if obj.type == 'ARMATURE' and obj.get(OWNER)
            and obj.get(ACTOR) and obj.get(SKELETON)]


def canonical_rigs(scene):
    collection = managed_collection(scene)
    by_identity = {}
    for obj in tagged_rigs(scene):
        key = registry_key(obj[ACTOR], obj[SKELETON])
        by_identity.setdefault(key, []).append(obj)
    for key, matches in by_identity.items():
        registered = collection.get(key) if collection is not None else None
        if registered in matches:
            yield registered
        elif len(matches) == 1 and (collection is None or key not in collection):
            yield matches[0]


def forget_rig(scene, obj):
    collection = managed_collection(scene)
    if collection is not None:
        key = registry_key(obj[ACTOR], obj[SKELETON])
        if collection.get(key) == obj:
            collection[key] = False


# ===================================================================== face
def schema_face(schema):
    """The face value names a rig declaration offers, or None for a bones-only stream."""
    if schema.get('face') != 1:
        return None
    names = schema.get('face_channels')
    if (not isinstance(names, list) or not 1 <= len(names) <= MAX_FACE_CHANNELS
            or len(set(map(str, names))) != len(names)
            or not all(isinstance(name, str) and FACE_NAME.fullmatch(name)
                       and not name.startswith('rgbmocap') for name in names)):
        raise ValueError('Invalid stream face declaration.')
    return tuple(names)


def face_channels(obj):
    """Face value names stored on an RGB MoCap armature (empty when it has none)."""
    try:
        names = json.loads(obj.get(FACE_CHANNELS, '[]'))
    except (TypeError, ValueError):
        return ()
    if not isinstance(names, list):
        return ()
    return tuple(name for name in names if isinstance(name, str) and FACE_NAME.fullmatch(name))


def setup_face(obj, names):
    """Create the face properties on a live stream armature, or rest them at neutral
    when the stream stops sending face."""
    if names is None:
        for name in face_channels(obj):
            if isinstance(obj.get(name), float):
                obj[name] = 0.0
        return ()
    for name in names:
        if not isinstance(obj.get(name), float):
            obj[name] = 0.0
            obj.id_properties_ui(name).update(min=0.0, max=1.0, soft_min=0.0, soft_max=1.0,
                                              description='RGB MoCap face value (ARKit)')
    stored = json.dumps(list(names))
    if obj.get(FACE_CHANNELS) != stored:
        obj[FACE_CHANNELS] = stored
    return names


ARKIT_PREFIX = re.compile(r'^(?:[A-Za-z0-9_]*blend_?shapes?\d*[._]|a\d{1,3}_|arkit[._]?|bs[._])',
                          re.IGNORECASE)


def face_words(name):
    """'A38_Mouth_Smile_Left', 'blendShape1.mouthSmile_L' and 'mouthSmileLeft' all give
    ['mouth', 'smile', 'left']."""
    name = ARKIT_PREFIX.sub('', name)
    words = [word.lower() for word in re.findall(r'[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+', name)]
    return [{'l': 'left', 'r': 'right'}.get(word, word) for word in words]


def match_face_keys(channels, key_names):
    """{face value: shape key name}. Exact names win, then case, separators, L/R and word order
    are ignored. Each shape key is used once; unmatched values are left out. When several
    shape keys fit, an ARKit-labelled one wins, such as Character Creator's A14_Eye_Blink_Left
    over its standard Eye_Blink_L."""
    rules = (lambda name: name, str.lower, lambda name: tuple(face_words(name)),
             lambda name: tuple(sorted(face_words(name))))
    matches, used = {}, set()
    for rule in rules:
        index = {}
        for key_name in sorted(key_names, key=lambda name: not ARKIT_PREFIX.match(name)):
            if key_name not in used:
                index.setdefault(rule(key_name), []).append(key_name)
        for channel in channels:
            if channel in matches or not face_words(channel):
                continue
            found = [name for name in index.get(rule(channel), ()) if name not in used]
            if found:
                matches[channel] = found[0]
                used.add(found[0])
    return {channel: matches[channel] for channel in channels if channel in matches}


def face_key_path(name):
    return f'key_blocks["{bpy.utils.escape_identifier(name)}"].value'


def face_drivers(keys):
    """Shape key drivers made by Link Face: [(F-curve, source object, face value name)]."""
    animation = keys.animation_data
    if animation is None:
        return []
    found = []
    for curve in animation.drivers:
        variables = curve.driver.variables
        if len(variables) == 1 and variables[0].name == FACE_VARIABLE:
            target = variables[0].targets[0]
            found.append((curve, target.id, target.data_path[2:-2]))
    return found


def face_meshes(context):
    return [obj for obj in context.selected_objects if obj.type == 'MESH' and obj.data.shape_keys
            and obj.library is None and obj.data.shape_keys.library is None]


def face_sources(scene):
    return [obj for obj in scene.objects if obj.type == 'ARMATURE' and face_channels(obj)]


def face_source(context):
    props = context.scene.rgbmocap_face
    if props.source is not None and face_channels(props.source):
        return props.source
    active = context.active_object
    if active is not None and active.type == 'ARMATURE' and face_channels(active):
        return active
    sources = face_sources(context.scene)
    return sources[0] if len(sources) == 1 else None


def face_rig_control(curve):
    """(armature, bone, axis, offset) when a shape key driver reads one face rig control
    linearly, as Character Creator's Rigify face rig does: KS*(max(0,1.0*V0/0.01535)) with V0
    the control's Y location. Moving the control by value x offset gives the key that value."""
    driver = curve.driver
    variables = list(driver.variables)
    gain = 1.0
    if driver.type in {'AVERAGE', 'SUM'} and len(variables) == 1:
        found = variables[0]
    elif driver.type == 'SCRIPTED' and variables:
        expression = driver.expression.replace(' ', '')
        found = None
        for variable in variables:
            match = re.search(rf'(?<![\w.])(?:(-?\d+(?:\.\d+)?)\*)?{re.escape(variable.name)}/(-?\d+(?:\.\d+)?)',
                              expression) if variable.type == 'TRANSFORMS' else None
            if match and float(match.group(2)):
                found = variable
                gain = float(match.group(1) or 1) / float(match.group(2))
                break
        if found is None:
            return None
        # Strength multipliers such as KS* (facerig key_strength) scale the control's effect.
        for variable in variables:
            if variable.type == 'SINGLE_PROP' and re.search(rf'(?<![\w.]){re.escape(variable.name)}\*', expression):
                target = variable.targets[0]
                try:
                    gain *= float(target.id.path_resolve(target.data_path))
                except (AttributeError, ValueError, TypeError):
                    return None
    else:
        return None
    target = found.targets[0]
    rig = target.id
    if (found.type != 'TRANSFORMS' or rig is None or getattr(rig, 'type', None) != 'ARMATURE'
            or target.bone_target not in rig.pose.bones or target.transform_space != 'TRANSFORM_SPACE'
            or target.transform_type not in {'LOC_X', 'LOC_Y', 'LOC_Z'} or abs(gain) < 1e-9
            or rig.library is not None):
        return None
    return rig, target.bone_target, 'XYZ'.index(target.transform_type[-1]), 1.0 / gain


def plain_driver(curve):
    """Pass the driver value through unchanged. New driver F-curves can come with a Generator
    modifier or (Blender 5) default (0,0)-(1,1) keys, whose Bezier lookup flattens values below
    about 0.0001, and face rig controls move by less than that for subtle expressions."""
    for modifier in list(curve.modifiers):
        curve.modifiers.remove(modifier)
    points = curve.keyframe_points
    while len(points):
        points.remove(points[-1], fast=True)
    curve.update()


def is_face_driver(curve):
    variables = curve.driver.variables
    return len(variables) > 0 and all(variable.name == FACE_VARIABLE or
                                      variable.name.startswith(FACE_VARIABLE + '_') for variable in variables)


def rig_face_drivers(rig):
    """Face rig control drivers made by Link Face: [(F-curve, [(source, face value, offset)])]."""
    animation = rig.animation_data
    if animation is None:
        return []
    found = []
    for curve in animation.drivers:
        if not curve.data_path.startswith('pose.bones[') or not is_face_driver(curve):
            continue
        offsets = dict(re.findall(r'(\w+)\*\(([-+\d.eE]+)\)', curve.driver.expression))
        terms = [(variable.targets[0].id, variable.targets[0].data_path[2:-2], float(offsets[variable.name]))
                 for variable in curve.driver.variables if variable.name in offsets]
        if len(terms) == len(curve.driver.variables):
            found.append((curve, terms))
    return found


def link_face_rig(source, controls):
    """Drive face rig controls: each moves by the sum of face value x offset for the face values
    whose shape keys it drives. Returns (controls driven, controls driven by something else)."""
    driven, skipped = 0, []
    for (rig, bone, axis), terms in controls.items():
        path = f'pose.bones["{bpy.utils.escape_identifier(bone)}"].location'
        animation = rig.animation_data
        existing = animation.drivers.find(path, index=axis) if animation is not None else None
        if existing is not None:
            if not is_face_driver(existing):
                skipped.append(f'{bone} {"XYZ"[axis]}')
                continue
            rig.driver_remove(path, axis)
        curve = rig.driver_add(path, axis)
        plain_driver(curve)
        driver = curve.driver
        driver.type = 'SCRIPTED'
        parts = []
        for index, (channel, offset) in enumerate(sorted(terms.items())):
            variable = driver.variables.new()
            variable.name = FACE_VARIABLE if index == 0 else f'{FACE_VARIABLE}_{index}'
            variable.type = 'SINGLE_PROP'
            variable.targets[0].id_type = 'OBJECT'
            variable.targets[0].id = source
            variable.targets[0].data_path = f'["{channel}"]'
            parts.append(f'{variable.name}*({offset:.6g})')
        driver.expression = '+'.join(parts)
        driven += 1
    return driven, skipped


def unlink_face_rig(rig):
    removed = 0
    for curve, _ in rig_face_drivers(rig):
        path, axis = curve.data_path, curve.array_index
        rig.driver_remove(path, axis)
        bone = rig.path_resolve(path.rsplit('.', 1)[0], False)
        if bone is not None:
            bone.location[axis] = 0.0
        removed += 1
    return removed


def link_face(source, obj, controls=None):
    """Drive the mesh's matching shape keys from the source armature's face values. A shape key
    a face rig control already drives is collected in controls, to drive that control instead.
    Returns (linked, missing value names, shape keys already driven by something else)."""
    keys = obj.data.shape_keys
    channels = face_channels(source)
    names = [block.name for block in keys.key_blocks if block != keys.reference_key]
    matches = match_face_keys(channels, names)
    ours = {curve.data_path for curve, *_ in face_drivers(keys)}
    animation = keys.animation_data
    busy = []
    for channel, key_name in matches.items():
        path = face_key_path(key_name)
        existing = animation.drivers.find(path) if animation is not None and path not in ours else None
        if existing is not None:
            control = face_rig_control(existing) if controls is not None else None
            if control is None:
                busy.append(key_name)
            else:
                rig, bone, axis, offset = control
                controls.setdefault((rig, bone, axis), {})[channel] = offset
            continue
        if path in ours:
            keys.driver_remove(path)
        curve = keys.driver_add(path)
        plain_driver(curve)
        driver = curve.driver
        driver.type = 'AVERAGE'
        variable = driver.variables.new()
        variable.name = FACE_VARIABLE
        variable.type = 'SINGLE_PROP'
        variable.targets[0].id_type = 'OBJECT'
        variable.targets[0].id = source
        variable.targets[0].data_path = f'["{channel}"]'
        animation = keys.animation_data
    linked = len(matches) - len(busy)
    return linked, [channel for channel in channels if channel not in matches], busy


def unlink_face(obj):
    keys = obj.data.shape_keys
    removed = 0
    for curve, *_ in face_drivers(keys):
        path = curve.data_path
        keys.driver_remove(path)
        block = keys.path_resolve(path.rsplit('.', 1)[0], False)
        if block is not None:
            block.value = 0.0
        removed += 1
    return removed


def slot_curve(action, slot, path, index):
    """The F-curve for path/index in the action's channels for this slot, created when missing."""
    if slot is None:
        raise ValueError('The rig\'s Action has no slot for it. Reassign the Action, then bake again.')
    if not len(action.layers):
        action.layers.new('Layer')
    layer = action.layers[0]
    strip = layer.strips[0] if len(layer.strips) else layer.strips.new(type='KEYFRAME')
    bag = strip.channelbag(slot, ensure=True)
    return bag.fcurves.find(path, index=index) or bag.fcurves.new(path, index=index)


def bake_face_rig(rig):
    """Key the face rig controls Link Face drives from the baked face values, in the rig's
    current Action, then remove those drivers. Returns the number of control channels baked."""
    drivers = rig_face_drivers(rig)
    if not drivers:
        raise ValueError(f'{rig.name} has no linked face controls.')
    recorded = {}
    for _, terms in drivers:
        for source, _, _ in terms:
            if source not in recorded:
                has_action = (source is not None and source.animation_data is not None
                              and source.animation_data.action is not None)
                recorded[source] = ({curve.data_path: curve for curve in _slot_fcurves(source)
                                     if curve.array_index == 0} if has_action else {})
    animation = rig.animation_data
    if animation.use_tweak_mode:
        raise ValueError('Exit NLA Tweak Mode before baking.')
    if animation.action is None:
        action = bpy.data.actions.new(f'{rig.name} Face RGB MoCap')
        slot = action.slots.new('OBJECT', rig.name)
        animation.action = action
        animation.action_slot = slot
    action = animation.action
    linear = bpy.types.Keyframe.bl_rna.properties['interpolation'].enum_items['LINEAR'].value
    baked = []
    for curve, terms in drivers:
        sources = [(recorded[source].get(f'["{name}"]'), offset) for source, name, offset in terms]
        if not sources or any(found is None or not len(found.keyframe_points) for found, _ in sources):
            continue
        points = sources[0][0].keyframe_points
        coords = array('f', [0]) * (2 * len(points))
        points.foreach_get('co', coords)
        for index in range(0, len(coords), 2):
            coords[index + 1] = sum(found.evaluate(coords[index]) * offset for found, offset in sources)
        target = slot_curve(action, animation.action_slot, curve.data_path, curve.array_index)
        while len(target.keyframe_points):
            target.keyframe_points.remove(target.keyframe_points[-1], fast=True)
        target.keyframe_points.add(len(points))
        target.keyframe_points.foreach_set('co', coords)
        target.keyframe_points.foreach_set('interpolation', array('i', [linear]) * len(points))
        target.update()
        baked.append((curve.data_path, curve.array_index))
    if not baked:
        raise ValueError('The face source has no recorded face yet. Bake the stream first.')
    for path, axis in baked:
        rig.driver_remove(path, axis)
    return len(baked)


def face_rigs(context):
    """Armatures with Link Face control drivers among the selected objects and the armatures
    that deform the selected meshes."""
    rigs = {obj for obj in context.selected_objects if obj.type == 'ARMATURE'}
    for obj in face_meshes(context):
        rigs.update(modifier.object for modifier in obj.modifiers
                    if modifier.type == 'ARMATURE' and modifier.object is not None)
    return sorted((rig for rig in rigs if rig_face_drivers(rig)), key=lambda rig: rig.name)


def bake_face(obj):
    """Copy the baked face values the mesh's Link Face drivers read into a shape key Action,
    then remove those drivers. Returns the number of shape keys baked."""
    keys = obj.data.shape_keys
    drivers = face_drivers(keys)
    if not drivers:
        raise ValueError(f'{obj.name} has no linked face. Use Link Face first.')
    recorded = {}
    for _, source, name in drivers:
        if source is None or source.animation_data is None or source.animation_data.action is None:
            continue
        if source not in recorded:
            recorded[source] = {curve.data_path: curve for curve in _slot_fcurves(source)
                                if curve.array_index == 0}
    if not any(recorded.values()):
        raise ValueError('The face source has no recorded face yet. Bake the stream first.')
    animation = keys.animation_data_create()
    if animation.use_tweak_mode:
        raise ValueError('Exit NLA Tweak Mode before baking.')
    action = bpy.data.actions.new(f'{obj.name} Face RGB MoCap')
    slot = action.slots.new('KEY', keys.name)
    bag = action.layers.new('Face').strips.new(type='KEYFRAME').channelbag(slot, ensure=True)
    baked = []
    for curve, source, name in drivers:
        recorded_curve = recorded.get(source, {}).get(f'["{name}"]')
        if recorded_curve is None or not len(recorded_curve.keyframe_points):
            continue
        points = recorded_curve.keyframe_points
        coords = array('f', [0]) * (2 * len(points))
        points.foreach_get('co', coords)
        interpolation = array('i', [0]) * len(points)
        points.foreach_get('interpolation', interpolation)
        target = bag.fcurves.new(curve.data_path, index=0)
        target.keyframe_points.add(len(points))
        target.keyframe_points.foreach_set('co', coords)
        target.keyframe_points.foreach_set('interpolation', interpolation)
        target.update()
        baked.append(curve.data_path)
    if not baked:
        bpy.data.actions.remove(action)
        raise ValueError('The face source has no recorded face yet. Bake the stream first.')
    previous, previous_slot = animation.action, animation.action_slot
    try:
        animation.action = action
        animation.action_slot = slot
    except (TypeError, RuntimeError):
        animation.action = previous
        if previous is not None:
            animation.action_slot = previous_slot
        bpy.data.actions.remove(action)
        raise
    if previous is not None:
        previous.use_fake_user = True
    for path in baked:
        keys.driver_remove(path)
    return len(baked)


class RigTarget:
    def __init__(self, context, schema):
        bones = schema['bones']
        if not 1 <= len(bones) <= 128:
            raise ValueError('Unsupported skeleton description')
        names, parents, binds = [], [], []
        for index, bone in enumerate(bones):
            name, parent, rows, length = bone
            if (not isinstance(name, str) or not 1 <= len(name.encode('utf-8')) <= 63
                    or '\0' in name or name in names or type(parent) is not int
                    or (parent != -1 if index == 0 else not 0 <= parent < index)
                    or not 0.0001 <= length <= 10 or len(rows) != 12
                    or not all(math.isfinite(x) for x in rows)):
                raise ValueError('Invalid bone description')
            bind = matrix(rows)
            axes = bind.to_3x3()
            if (abs(axes.determinant()-1) > 0.001 or
                    any(abs(axes.col[j].dot(axes.col[k])-(j == k)) > 0.001
                        for j in range(3) for k in range(3))):
                raise ValueError('Invalid rest rotation')
            names.append(name)
            parents.append(parent)
            binds.append((bind, length))

        key = sha256(json.dumps(bones, ensure_ascii=False, separators=(',', ':')).encode('utf-8')).hexdigest()
        actor = schema['actor']
        registry = registry_key(actor, key)
        collection = managed_collection(context.scene)
        obj = next((obj for obj in canonical_rigs(context.scene)
                    if obj[ACTOR] == actor and obj[SKELETON] == key), None)
        if obj is not None:
            if context.view_layer.objects.get(obj.name) is None:
                raise ValueError('The stream armature is excluded from this view layer.')
        else:
            if (collection is None or registry not in collection) and any(
                    rig[ACTOR] == actor and rig[SKELETON] == key for rig in tagged_rigs(context.scene)):
                raise ValueError('Several legacy armatures share this stream ID. Keep one before reconnecting.')
            obj = self.create_rig(context, collection, names, parents, binds, schema['name'])
            obj[OWNER], obj[ACTOR], obj[SKELETON] = True, actor, key
            for index, name in enumerate(names):
                obj.data.bones[name][BONE_INDEX] = index
        indexed = {bone[BONE_INDEX]: bone for bone in obj.data.bones if BONE_INDEX in bone}
        ordered = [indexed.get(i) for i in range(len(names))]
        if (len(indexed) != sum(BONE_INDEX in bone for bone in obj.data.bones)
                or not matching_hierarchy(ordered, parents)):
            raise ValueError('Stream armature hierarchy was edited. Restore its original parent links to reconnect.')
        actual = [bone.matrix_local.copy() for bone in ordered]
        self.object, self.names, self.parents = obj, [bone.name for bone in ordered], parents
        self.bind_inverse = [
            (actual[parent].inverted() @ actual[index] if parent >= 0 else actual[index]).inverted()
            for index, parent in enumerate(parents)]
        collection = managed_collection(context.scene)
        if collection is not None:
            collection[registry] = obj
        self.face = setup_face(obj, schema_face(schema))

    @staticmethod
    def create_rig(context, collection, names, parents, binds, actor_name):
        if collection is None:
            collection = bpy.data.collections.new(COLLECTION)
            collection[OWNER] = True
            context.scene.collection.children.link(collection)
        armature = bpy.data.armatures.new(actor_name)
        obj = bpy.data.objects.new(actor_name, armature)
        object_name = obj.name
        collection.objects.link(obj)
        obj.show_in_front = True
        armature.display_type = 'OCTAHEDRAL'
        previous = context.view_layer.objects.active
        try:
            if context.view_layer.objects.get(obj.name) is None:
                raise ValueError('The stream collection is excluded from this view layer.')
            obj.select_set(True)
            context.view_layer.objects.active = obj
            with context.temp_override(object=obj, active_object=obj,
                                       selected_objects=[obj], selected_editable_objects=[obj]):
                bpy.ops.object.mode_set(mode='EDIT')
                try:
                    for index, (bind, length) in enumerate(binds):
                        edit = armature.edit_bones.new(names[index])
                        edit.head = bind.translation
                        edit.tail = bind.translation + bind.to_3x3().col[1] * length
                        edit.align_roll(bind.to_3x3().col[2])
                        if parents[index] >= 0:
                            edit.parent = armature.edit_bones[names[parents[index]]]
                finally:
                    bpy.ops.object.mode_set(mode='OBJECT')
        except Exception:
            bpy.data.objects.remove(obj, do_unlink=True)
            bpy.data.armatures.remove(armature)
            raise
        finally:
            context.view_layer.objects.active = previous
            if object_name in bpy.data.objects:
                obj.select_set(False)
        return obj

    def basis(self, payload, offset):
        values = struct.unpack_from(f'<{len(self.names)*12}f', payload, offset)
        if not all(math.isfinite(value) for value in values):
            raise ValueError('Invalid pose numbers.')
        matrices = [matrix(values[i:i+12]) for i in range(0, len(values), 12)]
        inverses = [pose.inverted() for pose in matrices]
        for i, parent in enumerate(self.parents):
            relative = inverses[parent] @ matrices[i] if parent >= 0 else matrices[i]
            yield self.bind_inverse[i] @ relative

    def apply(self, payload, offset):
        for name, basis in zip(self.names, self.basis(payload, offset)):
            self.object.pose.bones[name].matrix_basis = basis

    def apply_face(self, values):
        obj = self.object
        for name, value in zip(self.face, values or (0.0,) * len(self.face)):
            obj[name] = value
        obj.update_tag()


class BakeJob:
    def __init__(self, context, rig, schema):
        self.scene = context.scene
        self.layer = context.view_layer
        self.rig = rig
        self.actor = schema['actor']
        self.key = rig.object[SKELETON]
        self.fields = []
        self.tracks = []
        self.previous = [None] * len(rig.names)
        for name in rig.names:
            bone = rig.object.pose.bones[name]
            mode = bone.rotation_mode
            prop = {'QUATERNION': 'rotation_quaternion',
                    'AXIS_ANGLE': 'rotation_axis_angle'}.get(mode, 'rotation_euler')
            channels = [('location', 3), (prop, 3 if prop == 'rotation_euler' else 4), ('scale', 3)]
            fields = [(bone.path_from_id(path), index) for path, size in channels for index in range(size)]
            self.fields.append((mode, fields))
            self.tracks.append([array('f') for _ in fields])
        self.face = rig.face
        self.face_count = 0
        self.face_tracks = [array('f') for _ in rig.face]
        self.times = array('f')
        self.interpolation = array('i')
        self.last_frame = -1
        self.count = None
        self.last_progress = time.monotonic()
        self.action = None
        self.curves = None

    def start(self, payload):
        meta = json.loads(payload)
        fps, count = float(meta['fps']), int(meta['frames'])
        face = meta.get('face', 0)
        if (meta['actor'] != self.actor or meta['rig'] != self.key or
                not math.isfinite(fps) or not 0 < fps <= 240 or not 1 <= count <= MAX_BAKE_FRAMES
                or type(face) is not int or face not in {0, len(self.face)}):
            raise ValueError('Unexpected bake source.')
        self.count = count
        self.face_count = face
        self.rate = self.scene.render.fps / (self.scene.render.fps_base * fps)
        enums = bpy.types.Keyframe.bl_rna.properties['interpolation'].enum_items
        self.linear = enums['LINEAR'].value
        self.constant = enums['CONSTANT'].value

    def receive(self, payload):
        pose_size = 4 + len(self.rig.names) * 48
        size = pose_size + self.face_count * 4
        if self.count is None or not payload or len(payload) % size:
            raise ValueError('Invalid bake frame data.')
        for offset in range(0, len(payload), size):
            frame, = struct.unpack_from('<I', payload, offset)
            if not self.last_frame < frame < self.count:
                raise ValueError('Unexpected bake frame number.')
            if self.times and frame > self.last_frame + 1:
                self.interpolation[-1] = self.constant
            self.last_frame = frame
            self.times.append(1 + frame * self.rate)
            self.interpolation.append(self.linear)
            for i, basis in enumerate(self.rig.basis(payload, offset+4)):
                location, rotation, scale = basis.decompose()
                mode, _ = self.fields[i]
                previous = self.previous[i]
                if mode in ('QUATERNION', 'AXIS_ANGLE'):
                    if previous is not None and previous.dot(rotation) < 0:
                        rotation.negate()
                    self.previous[i] = rotation
                    values = tuple(rotation) if mode == 'QUATERNION' else (rotation.angle, *rotation.axis)
                else:
                    euler = rotation.to_euler(mode, previous) if previous is not None else rotation.to_euler(mode)
                    self.previous[i] = euler
                    values = tuple(euler)
                for track, value in zip(self.tracks[i], (*location, *values, *scale)):
                    track.append(value)
            if self.face_count:
                face = struct.unpack_from(f'<{self.face_count}f', payload, offset + pose_size)
                if not all(math.isfinite(value) for value in face):
                    raise ValueError('Invalid face numbers.')
                for track, value in zip(self.face_tracks, face):
                    track.append(value)

    def prepare_action(self):
        if not self.times:
            raise ValueError('There are no recorded frames to bake.')
        obj = self.rig.object
        self.action = bpy.data.actions.new(f'{obj.name} RGB MoCap')
        self.slot = self.action.slots.new('OBJECT', obj.name)
        strip = self.action.layers.new('Motion').strips.new(type='KEYFRAME')
        self.bag = strip.channelbag(self.slot, ensure=True)
        bones = ((path, component, values) for (_, fields), tracks in zip(self.fields, self.tracks)
                 for (path, component), values in zip(fields, tracks))
        face = ((f'["{name}"]', 0, values) for name, values in zip(self.face, self.face_tracks)
                if self.face_count)
        self.curves = iter((*bones, *face))

    def write_curves(self, until):
        while time.perf_counter() < until:
            curve_data = next(self.curves, None)
            if curve_data is None:
                return True
            path, component, values = curve_data
            curve = self.bag.fcurves.new(path, index=component)
            curve.keyframe_points.add(len(self.times))
            coords = array('f', [0]) * (2 * len(self.times))
            coords[::2], coords[1::2] = self.times, values
            curve.keyframe_points.foreach_set('co', coords)
            curve.keyframe_points.foreach_set('interpolation', self.interpolation)
            curve.update()
        return False

    def check_context(self, context):
        obj = self.rig.object
        if (context.scene != self.scene or context.view_layer != self.layer or context.mode != 'OBJECT'
                or context.view_layer.objects.get(obj.name) != obj):
            raise ValueError('Bake stopped because the Blender scene or mode changed.')

    def commit(self):
        obj = self.rig.object
        if not obj.get(OWNER) or any(
                obj.pose.bones.get(name) is None or obj.pose.bones[name].rotation_mode != mode
                for name, (mode, _) in zip(self.rig.names, self.fields)):
            raise ValueError('The rig changed during baking.')
        animation = obj.animation_data_create()
        if animation.use_tweak_mode:
            raise ValueError('Exit NLA Tweak Mode before baking.')
        previous, slot = animation.action, animation.action_slot
        try:
            animation.action = self.action
            animation.action_slot = self.slot
        except (TypeError, RuntimeError):
            animation.action = previous
            if previous is not None:
                animation.action_slot = slot
            raise
        if previous is not None:
            previous.use_fake_user = True
        self.action = None
        forget_rig(self.scene, obj)
        del obj[OWNER]
        obj.hide_set(False)

    def cancel(self):
        if self.action is not None:
            bpy.data.actions.remove(self.action)


class Receiver:
    def __init__(self):
        self.sock = None
        self.data = bytearray()
        self.schemas = {}
        self.rigs = {}
        self.sequence = -1
        self.snapshot = None
        self.view_layer = None
        self.visible = None
        self.selected = None
        self.bake = None
        self.bake_pending = False
        self.bake_status = ''
        self.detached = set()
        self.scene_id = self.target_layer = None
        self.generation = 0
        self.selection_requested = False
        self.face_requested = False
        self.face_packet = None
        self.paused_for_context = False
        self.status = 'Disconnected'

    def connect(self, port, context=None):
        self.close()
        self.sock = socket.create_connection(('127.0.0.1', port), timeout=.15)
        self.sock.setblocking(False)
        if context is not None:
            self.scene_id, self.target_layer = context.scene.session_uid, context.view_layer.name
        self.status = 'Connected · waiting for people'

    def close(self, status='Disconnected'):
        self.generation += 1
        if self.bake is not None:
            self.stop_bake('Bake stopped because the stream disconnected.')
        self.bake_pending = False
        self.detached.clear()
        if self.sock is not None:
            self.sock.close()
        self.sock = None
        self.data.clear()
        self.schemas.clear()
        self.rigs.clear()
        self.sequence = -1
        self.snapshot = None
        self.view_layer = None
        self.visible = None
        self.selected = None
        self.scene_id = self.target_layer = None
        self.selection_requested = False
        self.face_requested = False
        self.face_packet = None
        self.paused_for_context = False
        self.status = status

    def in_target(self, context):
        return self.scene_id == context.scene.session_uid and self.target_layer == context.view_layer.name

    def bake_target(self, context):
        if (self.sock is None or self.bake_pending or self.bake is not None
                or context.mode != 'OBJECT' or not self.in_target(context)
                or self.view_layer != context.view_layer):
            return None
        targets = [(rig, self.schemas[slot]) for slot, rig in self.rigs.items()
                   if self.schemas[slot].get('bake') == 1]
        return next((pair for pair in targets if pair[0].object == context.active_object),
                    targets[0] if len(targets) == 1 else None)

    def request_bake(self, context):
        target = self.bake_target(context)
        if target is None:
            raise ValueError('Select an actively streaming armature in Object Mode.')
        job = BakeJob(context, *target)
        self.sock.sendall(b'B' + bytes.fromhex(job.actor) + bytes.fromhex(job.key))
        self.bake = job
        self.bake_pending = True
        self.bake_status = 'Requesting recorded motion…'

    def stop_bake(self, message):
        if self.bake is not None:
            self.bake.cancel()
        self.bake = None
        self.bake_status = message

    def bake_packet(self, kind, payload):
        job = self.bake
        if kind in (ord('F'), ord('Z')):
            self.bake_pending = False
        if job is None:
            return
        job.last_progress = time.monotonic()
        try:
            if kind == ord('H'):
                job.start(payload)
            elif kind == ord('D'):
                job.receive(payload)
                self.bake_status = f'Receiving motion · {len(job.times)} recorded frames'
            elif kind == ord('Z'):
                job.prepare_action()
                self.bake_status = 'Writing Blender keyframes…'
            else:
                self.stop_bake(payload.decode('utf-8', errors='replace'))
        except (ValueError, TypeError, KeyError, RuntimeError, ReferenceError, struct.error) as error:
            self.stop_bake(str(error))

    def advance_bake(self, context):
        job = self.bake
        if job is None:
            return False
        try:
            job.check_context(context)
            if job.curves is None:
                if time.monotonic() - job.last_progress > 15:
                    self.stop_bake('The app stopped sending bake frames. Reconnect to retry.')
                    return True
                return False
            if not job.write_curves(time.perf_counter() + .008):
                return True
            job.commit()
        except (ValueError, TypeError, RuntimeError, ReferenceError) as error:
            self.stop_bake(str(error))
            return True
        self.detached.add(job.actor)
        self.rigs = {slot: rig for slot, rig in self.rigs.items() if self.schemas[slot]['actor'] != job.actor}
        self.visible.discard(job.rig.object)
        self.bake = None
        self.bake_status = f'Baked {len(job.times)} frames · rig disconnected'
        try:
            self.sock.sendall(b'A' + bytes.fromhex(job.actor))
        except OSError:
            self.close('Stream stopped after baking.')
        return True

    def faces_for(self, sequence):
        """{slot: face values} sent with this snapshot, or None when no face values came with it."""
        payload = self.face_packet
        if payload is None:
            return None
        face_sequence, count = SNAPSHOT.unpack_from(payload)
        if face_sequence != sequence:
            return None
        if count > MAX_ACTORS:
            raise ValueError('Too many faces in stream.')
        offset, faces = SNAPSHOT.size, {}
        for _ in range(count):
            slot, = struct.unpack_from('<I', payload, offset)
            names = schema_face(self.schemas[slot]) if slot in self.schemas else None
            if names is None or slot in faces:
                raise ValueError('Invalid face slot.')
            values = struct.unpack_from(f'<{len(names)}f', payload, offset + 4)
            if not all(math.isfinite(value) for value in values):
                raise ValueError('Invalid face numbers.')
            faces[slot] = values
            offset += 4 + 4 * len(names)
        if offset != len(payload):
            raise ValueError('Invalid face size.')
        return faces

    def apply(self, context, payload):
        sequence, count = SNAPSHOT.unpack_from(payload)
        if sequence <= self.sequence:
            return False
        if count > MAX_ACTORS:
            raise ValueError('Too many people in stream.')
        offset = SNAPSHOT.size
        entries = {}
        for _ in range(count):
            slot, _frame = ACTOR_FRAME.unpack_from(payload, offset)
            schema = self.schemas[slot]
            offset += ACTOR_FRAME.size
            end = offset + len(schema['bones']) * 48
            if slot in entries or end > len(payload):
                raise ValueError('Invalid pose size or slot.')
            entries[slot] = offset
            offset = end
        selected = None
        if offset < len(payload):
            total, = SELECTION_COUNT.unpack_from(payload, offset)
            offset += SELECTION_COUNT.size
            if total > MAX_ACTORS or len(payload) != offset + total * ACTOR_ID_BYTES:
                raise ValueError('Invalid stream selection.')
            selected = {payload[start:start + ACTOR_ID_BYTES].hex()
                        for start in range(offset, len(payload), ACTOR_ID_BYTES)}

        if selected is not None:
            self.detached.intersection_update(selected)
        visible = set()
        live = {}
        for slot, offset in entries.items():
            if self.schemas[slot]['actor'] in self.detached:
                continue
            rig = self.rigs.get(slot)
            if rig is None:
                rig = RigTarget(context, self.schemas[slot])
            rig.apply(payload, offset)
            live[slot] = rig
            visible.add(rig.object)
        self.rigs = live
        faces = self.faces_for(sequence)
        if faces is not None:
            for slot, rig in live.items():
                if rig.face:
                    rig.apply_face(faces.get(slot))
        if self.visible != visible:
            for obj in canonical_rigs(context.scene):
                if context.view_layer.objects.get(obj.name) == obj and obj.hide_get() == (obj in visible):
                    obj.hide_set(obj not in visible)
            self.visible = visible
        self.sequence = sequence
        self.selected = selected
        self.status = f'Connected · {count} people' if count else 'Connected · waiting for people'
        return True

    def tick(self, context):
        if self.sock is None:
            return False
        try:
            if self.scene_id is None:
                self.scene_id, self.target_layer = context.scene.session_uid, context.view_layer.name
            redraw = self.advance_bake(context)
            if self.sock is None:
                return True
            try:
                if len(self.data) < LIMIT:
                    chunk = self.sock.recv(256 * 1024)
                    if not chunk:
                        self.close('Stream stopped in RGB MoCap')
                        return True
                    self.data.extend(chunk)
            except BlockingIOError:
                pass
            stop = time.perf_counter() + .004
            while len(self.data) >= 5 and time.perf_counter() < stop:
                size, = struct.unpack_from('<I', self.data)
                if not 2 <= size <= LIMIT:
                    raise ValueError('Invalid stream message size.')
                if len(self.data) < size+4:
                    break
                kind = self.data[4]
                payload = bytes(self.data[5:size+4])
                del self.data[:size+4]
                if kind == ord('R'):
                    schema = json.loads(payload)
                    slot = schema['slot']
                    if (schema['version'] != 2 or type(slot) is not int or not 1 <= slot <= MAX_ACTORS
                            or not isinstance(schema['actor'], str) or len(schema['actor']) != 64
                            or not isinstance(schema['name'], str) or not 1 <= len(schema['bones']) <= 128):
                        raise ValueError('Invalid stream rig declaration.')
                    face = schema_face(schema)
                    self.schemas[slot] = schema
                    if schema.get('selection') == 1 and not self.selection_requested:
                        self.sock.sendall(b'V')
                        self.selection_requested = True
                    if face is not None and not self.face_requested:
                        self.sock.sendall(b'W')
                        self.face_requested = True
                    self.rigs.pop(slot, None)
                    self.snapshot = None
                elif kind == ord('S'):
                    self.snapshot = payload
                elif kind == ord('E') and self.face_requested:
                    self.face_packet = payload
                elif kind in (ord('H'), ord('D'), ord('Z'), ord('F')):
                    self.bake_packet(kind, payload)
                    redraw = True
                else:
                    raise ValueError('Unexpected stream message.')
            if len(self.data) > 2*LIMIT:
                raise ValueError('Sender exceeded receive limit.')
            if not self.in_target(context):
                if not self.paused_for_context:
                    self.paused_for_context = True
                    self.status = 'Paused · return to the connected scene and view layer'
                    return True
                return redraw
            if self.paused_for_context:
                self.paused_for_context = False
                self.sequence = -1
            if context.mode != 'OBJECT':
                self.rigs.clear()
                self.sequence = -1
                return False
            if context.view_layer != self.view_layer:
                self.view_layer = context.view_layer
                self.rigs.clear()
                self.sequence = -1
                self.visible = None
            updated = self.snapshot is not None and self.apply(context, self.snapshot)
            return redraw or updated
        except (OSError, ValueError, TypeError, KeyError, RuntimeError, ReferenceError, struct.error) as error:
            self.close(str(error))
            return True


def matching_hierarchy(bones, parents):
    return all(bone is not None for bone in bones) and all(
        bone.parent == (bones[parent] if parent >= 0 else None)
        for bone, parent in zip(bones, parents))


def matrix(values):
    return Matrix((values[:4], values[4:8], values[8:12], (0, 0, 0, 1)))


receiver = Receiver()


def tick():
    if receiver.tick(bpy.context) and bpy.context.screen:
        for area in bpy.context.screen.areas:
            if area.type == 'VIEW_3D':
                area.tag_redraw()
    if receiver.sock is None:
        return None
    interval = 0.02
    for slot in receiver.rigs:
        schema = receiver.schemas[slot]
        numerator, denominator = schema.get('fps_num'), schema.get('fps_den')
        if (type(numerator) is int and type(denominator) is int
                and 0 < denominator <= numerator <= 120 * denominator):
            interval = min(interval, 0.5 * denominator / numerator)
    return interval


def stop_timer():
    if bpy.app.timers.is_registered(tick):
        bpy.app.timers.unregister(tick)


def inactive_rigs(context):
    if receiver.sock is not None:
        # A missing pose can be a gap in a checked person's take.
        if receiver.selected is None or not receiver.in_target(context):
            return None
        selected, visible = receiver.selected, receiver.visible
    else:
        selected, visible = (), ()
    candidates = {obj for obj in canonical_rigs(context.scene)
            if obj.get(ACTOR) not in selected and obj not in visible
            and obj.library is None and len(obj.users_scene) == 1}
    users = bpy.data.user_map(subset=candidates) if candidates else {}
    return sorted((obj for obj in candidates if obj.override_library is None
                   and all(isinstance(user, (bpy.types.Collection, bpy.types.Scene))
                           for user in users.get(obj, ()))), key=lambda obj: obj.name)


@persistent
def before_load(_):
    stop_timer()
    receiver.close()
    receiver.object = None


@persistent
def after_undo(_):
    receiver.generation += 1
    receiver.rigs.clear()
    receiver.view_layer = None
    receiver.selected = None


class RGBMOCAP_OT_BoneStreamConnect(bpy.types.Operator):
    bl_idname = 'rgbmocap_bone_stream.connect'
    bl_label = 'Connect'

    def execute(self, context):
        try:
            receiver.connect(context.window_manager.rgbmocap_bone_stream_port, context)
        except OSError as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        if not bpy.app.timers.is_registered(tick):
            bpy.app.timers.register(tick)
        return {'FINISHED'}


class RGBMOCAP_OT_BoneStreamDisconnect(bpy.types.Operator):
    bl_idname = 'rgbmocap_bone_stream.disconnect'
    bl_label = 'Disconnect'

    def execute(self, context):
        stop_timer()
        receiver.close()
        return {'FINISHED'}


class RGBMOCAP_OT_BoneStreamClean(bpy.types.Operator):
    bl_idname = 'rgbmocap_bone_stream.clean'
    bl_label = 'Clean'
    bl_description = 'Remove RGB MoCap person rigs outside the current stream'
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT'

    def candidates(self, context):
        rigs = inactive_rigs(context)
        if rigs is None:
            self.report({'WARNING'}, 'Waiting for the current stream selection. Restart RGB MoCap if needed.')
        elif not rigs:
            self.report({'INFO'}, 'No inactive RGB MoCap rigs to clean.')
        return rigs

    def invoke(self, context, event):
        rigs = self.candidates(context)
        if not rigs:
            return {'CANCELLED'}
        self.confirmed_rigs = {obj.session_uid for obj in rigs}
        self.confirmed_context = (receiver.generation, context.scene.session_uid, context.view_layer.name)
        message = (f'Remove {len(rigs)} inactive RGB MoCap rig(s) from this scene?' if receiver.sock else
                   f'Stream is disconnected. Remove all {len(rigs)} eligible RGB MoCap rig(s) from this scene?')
        return context.window_manager.invoke_confirm(self, event, title='Clean RGB MoCap Rigs',
                                                     message=message, confirm_text='Remove')

    def execute(self, context):
        confirmation = getattr(self, 'confirmed_context', None)
        if context.mode != 'OBJECT' or (confirmation is not None and confirmation != (
                receiver.generation, context.scene.session_uid, context.view_layer.name)):
            self.report({'WARNING'}, 'Connection or scene changed. Open Clean again.')
            return {'CANCELLED'}
        rigs = self.candidates(context)
        if not rigs:
            return {'CANCELLED'}
        confirmed = getattr(self, 'confirmed_rigs', None)
        removed = 0
        for obj in rigs:
            if confirmed is not None and obj.session_uid not in confirmed:
                continue
            armature = obj.data
            forget_rig(context.scene, obj)
            bpy.data.objects.remove(obj, do_unlink=True)
            if armature.users == 0 and armature.library is None:
                bpy.data.armatures.remove(armature)
            removed += 1
        self.report({'INFO'}, f'Removed {removed} inactive RGB MoCap rig(s).')
        return {'FINISHED'} if removed else {'CANCELLED'}


class RGBMOCAP_OT_BoneStreamBake(bpy.types.Operator):
    bl_idname = 'rgbmocap_bone_stream.bake'
    bl_label = 'Bake'
    bl_description = 'Bake all recorded motion to the selected streaming rig and detach it'

    @classmethod
    def poll(cls, context):
        return receiver.bake_target(context) is not None

    def execute(self, context):
        try:
            receiver.request_bake(context)
        except (OSError, ValueError, RuntimeError, ReferenceError) as error:
            self.report({'WARNING'}, str(error))
            return {'CANCELLED'}
        return {'FINISHED'}


# RGB MoCap on this PC ---------------------------------------------------------------
# The stream comes only from this PC, so the add-on offers to get RGB MoCap when it
# finds no installation. Get_RGBMoCap.bat ships in the add-on ZIP.

APP_FOLDER = r'C:\RGBMoCap'  # Where Get_RGBMoCap.bat downloads it.
GET_SCRIPT = 'Get_RGBMoCap.bat'
_app = [0.0, None]


def app_folder_setting(context):
    addon = context.preferences.addons.get(__name__)
    return bpy.path.abspath(addon.preferences.app_folder) if addon and addon.preferences else ''


def app_state(context):
    """'installed', 'downloaded' or 'missing'; None where RGB MoCap does not run."""
    if sys.platform != 'win32':
        return None
    now = time.monotonic()
    if now - _app[0] > 3:  # The panel redraws often; look at the disk now and then.
        menu = os.path.join(os.environ.get('APPDATA', ''), 'Microsoft', 'Windows', 'Start Menu', 'Programs', 'RGB MoCap.lnk')
        folders = [f for f in (app_folder_setting(context), APP_FOLDER) if f]
        if os.path.isfile(menu) or any(os.path.isfile(os.path.join(f, 'SETUP_RECEIPT.json')) for f in folders):
            state = 'installed'
        elif os.path.isfile(os.path.join(APP_FOLDER, 'install_team.cmd')):
            state = 'downloaded'
        else:
            state = 'missing'
        _app[:] = now, state
    return _app[1]


def open_window(operator, path, done, missing):
    """Run a setup script in its own console window, where it asks its questions."""
    if not os.path.isfile(path):
        operator.report({'ERROR'}, missing)
        return {'CANCELLED'}
    try:
        os.startfile(path)
    except OSError as error:
        operator.report({'ERROR'}, f'Could not start {os.path.basename(path)}: {error}')
        return {'CANCELLED'}
    _app[0] = 0.0  # Look again once the window is done.
    operator.report({'INFO'}, done)
    return {'FINISHED'}


class RGBMOCAP_Preferences(AddonPreferences):
    bl_idname = __name__
    app_folder: StringProperty(
        name='RGB MoCap Folder', subtype='DIR_PATH',
        description='Set this when RGB MoCap is installed somewhere other than C:\\RGBMoCap')

    def draw(self, context):
        self.layout.prop(self, 'app_folder')
        _app[0] = 0.0


class RGBMOCAP_OT_GetApp(Operator):
    bl_idname = 'rgbmocap_bone_stream.get_app'
    bl_label = 'Get RGB MoCap'
    bl_description = ('Download RGB MoCap into C:\\RGBMoCap. A window opens: it checks for Git, '
                      'asks before installing it, and shows the download')

    @classmethod
    def poll(cls, context):
        return sys.platform == 'win32'

    def execute(self, context):
        return open_window(self, os.path.join(os.path.dirname(os.path.abspath(__file__)), GET_SCRIPT),
                           'Follow the window that opened. Then press Install RGB MoCap here.',
                           f'{GET_SCRIPT} is missing from this add-on. Install the add-on again from its ZIP.')


class RGBMOCAP_OT_InstallApp(Operator):
    bl_idname = 'rgbmocap_bone_stream.install_app'
    bl_label = 'Install RGB MoCap'
    bl_description = 'Run the team setup in C:\\RGBMoCap. A window opens and shows its progress'

    @classmethod
    def poll(cls, context):
        return sys.platform == 'win32'

    def execute(self, context):
        return open_window(self, os.path.join(APP_FOLDER, 'install_team.cmd'),
                           'Follow the window that opened. Then start RGB MoCap from the Start menu.',
                           'install_team.cmd was not found in C:\\RGBMoCap. Press Get RGB MoCap again.')


def draw_app_offer(layout, context):
    state = None if receiver.sock else app_state(context)
    if state not in ('missing', 'downloaded'):
        return
    box = layout.box()
    if state == 'missing':
        box.label(text='RGB MoCap is not on this PC.', icon='INFO')
        box.operator('rgbmocap_bone_stream.get_app', icon='IMPORT')
    else:
        box.label(text='RGB MoCap is downloaded.', icon='INFO')
        box.operator('rgbmocap_bone_stream.install_app', icon='SETTINGS')
    row = box.row()
    row.operator('preferences.addon_show', text='Installed Elsewhere?', icon='PREFERENCES').module = __name__


class RGBMOCAP_PT_BoneStream(bpy.types.Panel):
    bl_label = 'RGB MoCap Bone Stream'
    bl_idname = 'RGBMOCAP_PT_bone_stream'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'RGB MoCap'
    bl_order = 0

    def draw(self, context):
        layout = self.layout
        draw_app_offer(layout, context)
        wm = context.window_manager
        row = layout.row(align=True)
        field = row.row(align=True)
        field.enabled = not wm.rgbmocap_bone_stream_port_lock
        field.prop(wm, 'rgbmocap_bone_stream_port')
        row.prop(wm, 'rgbmocap_bone_stream_port_lock', text='',
                 icon='LOCKED' if wm.rgbmocap_bone_stream_port_lock else 'UNLOCKED')
        layout.operator('rgbmocap_bone_stream.disconnect' if receiver.sock else 'rgbmocap_bone_stream.connect')
        layout.operator('rgbmocap_bone_stream.bake')
        clean_row = layout.row()
        clean_row.operator_context = 'INVOKE_DEFAULT'
        clean_row.operator('rgbmocap_bone_stream.clean')
        layout.label(text=receiver.status)
        if receiver.bake_status:
            layout.label(text=receiver.bake_status)


class RGBMOCAP_FaceProps(bpy.types.PropertyGroup):
    source: PointerProperty(
        type=bpy.types.Object, name='Face Source',
        description='RGB MoCap armature whose face values drive the shape keys. Empty: the active or only one',
        poll=lambda self, obj: obj.type == 'ARMATURE' and bool(face_channels(obj)))
    result: StringProperty(options={'SKIP_SAVE'})


class RGBMOCAP_OT_FaceLink(bpy.types.Operator):
    bl_idname = 'rgbmocap_bone_stream.link_face'
    bl_label = 'Link Face'
    bl_description = ('Drive the matching ARKit shape keys of the selected meshes from the face source. '
                      'Select every face mesh (head, teeth, eyes, beard)')
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and face_source(context) is not None and bool(face_meshes(context))

    def execute(self, context):
        source = face_source(context)
        total = len(face_channels(source))
        lines, missing, busy, controls = [], None, [], {}
        for obj in face_meshes(context):
            linked, unmatched, driven = link_face(source, obj, controls)
            lines.append(f'{obj.name}: {linked} of {total} linked')
            missing = set(unmatched) if missing is None else missing & set(unmatched)
            busy += driven
        for rig in sorted({rig for rig, _, _ in controls}, key=lambda rig: rig.name):
            driven, skipped = link_face_rig(source, {key: terms for key, terms in controls.items() if key[0] == rig})
            lines.append(f'{rig.name}: {driven} face rig controls driven')
            busy += skipped
        missing = [name for name in face_channels(source) if name in (missing or ())]
        if missing:
            lines.append(f'{len(missing)} face values have no shape key (Info log lists them)')
        if busy:
            lines.append(f'Skipped {len(busy)} shape keys or controls driven by something else')
        context.scene.rgbmocap_face.result = '\n'.join(lines)
        details = lines[:-2 if missing and busy else -1 if missing or busy else None]
        if missing:
            details.append('No shape key for: ' + ', '.join(missing))
        if busy:
            details.append('Driven by something else, not changed: ' + ', '.join(busy))
        self.report({'INFO'}, '; '.join(details))
        return {'FINISHED'}


class RGBMOCAP_OT_FaceUnlink(bpy.types.Operator):
    bl_idname = 'rgbmocap_bone_stream.unlink_face'
    bl_label = 'Unlink'
    bl_description = ('Remove the Link Face drivers from the selected meshes and their face rig, '
                      'and rest those shape keys and controls at 0')
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and (any(face_drivers(obj.data.shape_keys) for obj in face_meshes(context))
                                             or bool(face_rigs(context)))

    def execute(self, context):
        rigs = face_rigs(context)
        removed = sum(unlink_face(obj) for obj in face_meshes(context)) + sum(map(unlink_face_rig, rigs))
        context.scene.rgbmocap_face.result = f'Removed {removed} face drivers'
        self.report({'INFO'}, f'Removed {removed} face drivers.')
        return {'FINISHED'}


class RGBMOCAP_OT_FaceBake(bpy.types.Operator):
    bl_idname = 'rgbmocap_bone_stream.bake_face'
    bl_label = 'Bake Face'
    bl_description = ('Copy the baked face into the selected meshes\' own shape key animation and key '
                      'their face rig controls, then remove the Link Face drivers, so the stream armature '
                      'is no longer needed')
    bl_options = {'UNDO'}

    @classmethod
    def poll(cls, context):
        return context.mode == 'OBJECT' and (any(face_drivers(obj.data.shape_keys) for obj in face_meshes(context))
                                             or bool(face_rigs(context)))

    def execute(self, context):
        lines = []
        for rig in face_rigs(context):
            try:
                lines.append(f'{rig.name}: keyed {bake_face_rig(rig)} face rig controls')
            except (ValueError, TypeError, RuntimeError) as error:
                lines.append(f'{rig.name}: {error}')
        for obj in face_meshes(context):
            if not face_drivers(obj.data.shape_keys):
                continue
            try:
                lines.append(f'{obj.name}: baked {bake_face(obj)} shape keys')
            except (ValueError, TypeError, RuntimeError) as error:
                lines.append(f'{obj.name}: {error}')
        context.scene.rgbmocap_face.result = '\n'.join(lines)
        self.report({'INFO'}, '; '.join(lines))
        return {'FINISHED'}


class RGBMOCAP_PT_BoneStreamFace(bpy.types.Panel):
    bl_label = 'Face'
    bl_idname = 'RGBMOCAP_PT_bone_stream_face'
    bl_parent_id = 'RGBMOCAP_PT_bone_stream'
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = 'RGB MoCap'

    def draw(self, context):
        layout = self.layout
        props = context.scene.rgbmocap_face
        layout.prop(props, 'source')
        source = face_source(context)
        if source is None:
            layout.label(text='Turn on Stream face in RGB MoCap.' if not face_sources(context.scene)
                         else 'Choose the Face Source armature.')
        elif props.source is None:
            layout.label(text='Using ' + source.name)
        meshes = face_meshes(context)
        layout.label(text=f'{len(meshes)} selected mesh(es) with shape keys' if meshes
                     else 'Select the character\'s face meshes.')
        row = layout.row(align=True)
        row.operator('rgbmocap_bone_stream.link_face')
        row.operator('rgbmocap_bone_stream.unlink_face')
        layout.operator('rgbmocap_bone_stream.bake_face')
        for line in props.result.splitlines():
            layout.label(text=line)


# ===================================================================== retarget
# Retargets the armature baked above ("Person N", Mixamo-style bone names, T-pose rest)
# onto a Reallusion CC3/CC4, Mixamo or (generated) Rigify rig.

SOURCE_REQUIRED = ("Hips", "Spine", "Spine1", "Spine2", "Neck", "Head",
                   "LeftUpLeg", "LeftLeg", "LeftFoot", "LeftToeBase",
                   "RightUpLeg", "RightLeg", "RightFoot", "RightToeBase",
                   "LeftShoulder", "LeftArm", "LeftForeArm", "LeftHand",
                   "RightShoulder", "RightArm", "RightForeArm", "RightHand")
FINGERS = (("Thumb", "Thumb"), ("Index", "Index"), ("Middle", "Mid"),
           ("Ring", "Ring"), ("Pinky", "Pinky"))


# =====================================================================  rig profiles
def _finalize(pairs, TB):
    """Drop target bones the rig does not have; a missing child joint means 'inherit'."""
    out, skipped = [], []
    for a, b, c, d in pairs:
        if b not in TB:
            skipped.append(b)
            continue
        if d and d not in TB:
            c = d = None
        out.append((a, b, c, d))
    return out, skipped


def cc3_profile(TB):
    P = "CC_Base_"
    m = [("Hips", "Hip", None, None),
         ("Spine", "Waist", "Spine1", "Spine01"), ("Spine1", "Spine01", "Spine2", "Spine02"),
         ("Spine2", "Spine02", "Neck", "NeckTwist01"), ("Neck", "NeckTwist01", "Head", "Head"),
         ("Head", "Head", None, None)]
    for s, t in (("Left", "L"), ("Right", "R")):
        m += [(f"{s}UpLeg", f"{t}_Thigh", f"{s}Leg", f"{t}_Calf"),
              (f"{s}Leg", f"{t}_Calf", f"{s}Foot", f"{t}_Foot"),
              (f"{s}Foot", f"{t}_Foot", f"{s}ToeBase", f"{t}_ToeBase"),
              (f"{s}ToeBase", f"{t}_ToeBase", None, None),
              (f"{s}Shoulder", f"{t}_Clavicle", f"{s}Arm", f"{t}_Upperarm"),
              (f"{s}Arm", f"{t}_Upperarm", f"{s}ForeArm", f"{t}_Forearm"),
              (f"{s}ForeArm", f"{t}_Forearm", f"{s}Hand", f"{t}_Hand"),
              (f"{s}Hand", f"{t}_Hand", f"{s}HandMiddle1", f"{t}_Mid1")]
        for sf, tf in FINGERS:
            m += [(f"{s}Hand{sf}1", f"{t}_{tf}1", f"{s}Hand{sf}2", f"{t}_{tf}2"),
                  (f"{s}Hand{sf}2", f"{t}_{tf}2", f"{s}Hand{sf}3", f"{t}_{tf}3"),
                  (f"{s}Hand{sf}3", f"{t}_{tf}3", None, None)]
    pairs, skipped = _finalize([(a, P + b, c, (P + d) if d else None) for a, b, c, d in m], TB)
    legs, twist = [], []
    for s, t in (("Left", "L"), ("Right", "R")):
        legs.append((s, P + f"{t}_Thigh", P + f"{t}_Calf", P + f"{t}_Foot", P + f"{t}_ToeBase"))
        twist += [(P + f"{t}_Upperarm", None, P + f"{t}_UpperarmTwist01", P + f"{t}_UpperarmTwist02", "UPPER"),
                  (P + f"{t}_Forearm", P + f"{t}_Hand", P + f"{t}_ForearmTwist01", P + f"{t}_ForearmTwist02", "LOWER"),
                  (P + f"{t}_Thigh", None, P + f"{t}_ThighTwist01", P + f"{t}_ThighTwist02", "UPPER"),
                  (P + f"{t}_Calf", P + f"{t}_Foot", P + f"{t}_CalfTwist01", P + f"{t}_CalfTwist02", "LOWER")]
    return dict(kind="CC3", label="Reallusion CC3/CC4", prefix=P, hip=P + "Hip",
                lthigh=P + "L_Thigh", rthigh=P + "R_Thigh", map=pairs, skipped=skipped,
                legs=legs, twist=twist, clav=_clavicles(pairs, ("LeftShoulder", "RightShoulder")),
                spine=[P + n for n in ("Waist", "Spine01", "Spine02", "NeckTwist01")],
                feet=[n for lg in legs for n in lg[3:5]])


def _clavicles(pairs, src_names):
    """(source clavicle, target clavicle, source child, target child) for mapped clavicles."""
    return [x for x in pairs if x[0] in src_names and x[2]]


def mixamo_prefix(TB):
    for b in TB:
        if b.name.endswith("Hips"):
            return b.name[:-4]
    return None


def mixamo_profile(TB):
    p = mixamo_prefix(TB)
    if p is None:
        raise RuntimeError("Target has no '*Hips' bone; it does not look like a Mixamo rig.")
    m = [("Hips", "Hips", None, None),
         ("Spine", "Spine", "Spine1", "Spine1"), ("Spine1", "Spine1", "Spine2", "Spine2"),
         ("Spine2", "Spine2", "Neck", "Neck"), ("Neck", "Neck", "Head", "Head"),
         ("Head", "Head", None, None)]
    for s in ("Left", "Right"):
        m += [(f"{s}UpLeg", f"{s}UpLeg", f"{s}Leg", f"{s}Leg"),
              (f"{s}Leg", f"{s}Leg", f"{s}Foot", f"{s}Foot"),
              (f"{s}Foot", f"{s}Foot", f"{s}ToeBase", f"{s}ToeBase"),
              (f"{s}ToeBase", f"{s}ToeBase", None, None),
              (f"{s}Shoulder", f"{s}Shoulder", f"{s}Arm", f"{s}Arm"),
              (f"{s}Arm", f"{s}Arm", f"{s}ForeArm", f"{s}ForeArm"),
              (f"{s}ForeArm", f"{s}ForeArm", f"{s}Hand", f"{s}Hand"),
              (f"{s}Hand", f"{s}Hand", f"{s}HandMiddle1", f"{s}HandMiddle1")]
        for f, _ in FINGERS:
            m += [(f"{s}Hand{f}1", f"{s}Hand{f}1", f"{s}Hand{f}2", f"{s}Hand{f}2"),
                  (f"{s}Hand{f}2", f"{s}Hand{f}2", f"{s}Hand{f}3", f"{s}Hand{f}3"),
                  (f"{s}Hand{f}3", f"{s}Hand{f}3", None, None)]
    pairs, skipped = _finalize([(a, p + b, c, (p + d) if d else None) for a, b, c, d in m], TB)
    legs = [(s, p + f"{s}UpLeg", p + f"{s}Leg", p + f"{s}Foot", p + f"{s}ToeBase")
            for s in ("Left", "Right")]
    return dict(kind="MIXAMO", label=f"Mixamo ({p or 'no prefix'})", prefix=p, hip=p + "Hips",
                lthigh=p + "LeftUpLeg", rthigh=p + "RightUpLeg", map=pairs, skipped=skipped,
                legs=legs, twist=[], clav=_clavicles(pairs, ("LeftShoulder", "RightShoulder")),
                spine=[p + n for n in ("Spine", "Spine1", "Spine2", "Neck")],
                feet=[n for lg in legs for n in lg[3:5]])


RIGIFY_FINGERS = (("Thumb", "thumb"), ("Index", "f_index"), ("Middle", "f_middle"),
                  ("Ring", "f_ring"), ("Pinky", "f_pinky"))
RIGIFY_IK_FK = ("upper_arm_parent.L", "upper_arm_parent.R", "thigh_parent.L", "thigh_parent.R")


def is_rigify(TB):
    return "ORG-spine" in TB and "torso" in TB


def rigify_profile(TB):
    """Generated Rigify rig (human metarig). The motion is solved on the ORG bones, which keep
    the metarig's anatomical rest pose, then baked onto the FK controls (see bake_rigify)."""
    if not is_rigify(TB):
        raise RuntimeError("Target has no 'ORG-spine' / 'torso' bones; it is not a generated Rigify rig.")
    O = "ORG-"
    # (source, target, source child, target child, metarig parent of the target)
    m = [("Hips", "spine", "Spine", "spine.001", None),
         ("Spine", "spine.001", "Spine1", "spine.002", "spine"),
         ("Spine1", "spine.002", "Spine2", "spine.003", "spine.001"),
         ("Spine2", "spine.003", "Neck", "spine.004", "spine.002"),
         ("Neck", "spine.004", "Head", "spine.006", "spine.003"),
         ("Head", "spine.006", None, None, "spine.004")]
    for s, x in (("Left", "L"), ("Right", "R")):
        m += [(f"{s}UpLeg", f"thigh.{x}", f"{s}Leg", f"shin.{x}", "spine"),
              (f"{s}Leg", f"shin.{x}", f"{s}Foot", f"foot.{x}", f"thigh.{x}"),
              (f"{s}Foot", f"foot.{x}", f"{s}ToeBase", f"toe.{x}", f"shin.{x}"),
              (f"{s}ToeBase", f"toe.{x}", None, None, f"foot.{x}"),
              (f"{s}Shoulder", f"shoulder.{x}", f"{s}Arm", f"upper_arm.{x}", "spine.003"),
              (f"{s}Arm", f"upper_arm.{x}", f"{s}ForeArm", f"forearm.{x}", f"shoulder.{x}"),
              (f"{s}ForeArm", f"forearm.{x}", f"{s}Hand", f"hand.{x}", f"upper_arm.{x}"),
              (f"{s}Hand", f"hand.{x}", f"{s}HandMiddle1", f"f_middle.01.{x}", f"forearm.{x}")]
        for sf, rf in RIGIFY_FINGERS:
            m += [(f"{s}Hand{sf}1", f"{rf}.01.{x}", f"{s}Hand{sf}2", f"{rf}.02.{x}", f"hand.{x}"),
                  (f"{s}Hand{sf}2", f"{rf}.02.{x}", f"{s}Hand{sf}3", f"{rf}.03.{x}", f"{rf}.01.{x}"),
                  (f"{s}Hand{sf}3", f"{rf}.03.{x}", None, None, f"{rf}.02.{x}")]
    meta_parent = {O + t: (O + mp if mp else None) for _, t, _, _, mp in m}
    pairs, skipped = _finalize([(a, O + b, c, (O + d) if d else None) for a, b, c, d, _ in m], TB)
    if not any(t == O + "spine" for _, t, _, _ in pairs):
        raise RuntimeError("Rigify rig has no ORG-spine bone.")
    mapped = {t for _, t, _, _ in pairs}
    vparent = {}                       # nearest mapped metarig ancestor (the solve hierarchy)
    for t in mapped:
        p = meta_parent.get(t)
        while p and p not in mapped:
            p = meta_parent.get(p)
        vparent[t] = p
    legs = [(s, O + f"thigh.{x}", O + f"shin.{x}", O + f"foot.{x}", O + f"toe.{x}")
            for s, x in (("Left", "L"), ("Right", "R"))]
    # FK control <- ORG bone whose rest-relative rotation it receives. torso also carries the
    # hip translation; hips gets the same rotation as torso (pelvis rigid with the hips).
    controls = [("torso", "spine"), ("hips", "spine"), ("spine_fk", "spine"),
                ("spine_fk.001", "spine.001"), ("spine_fk.002", "spine.002"),
                ("spine_fk.003", "spine.003"), ("neck", "spine.004"), ("head", "spine.006")]
    for x in ("L", "R"):
        controls += [(f"shoulder.{x}", f"shoulder.{x}"), (f"upper_arm_fk.{x}", f"upper_arm.{x}"),
                     (f"forearm_fk.{x}", f"forearm.{x}"), (f"hand_fk.{x}", f"hand.{x}"),
                     (f"thigh_fk.{x}", f"thigh.{x}"), (f"shin_fk.{x}", f"shin.{x}"),
                     (f"foot_fk.{x}", f"foot.{x}"), (f"toe_fk.{x}", f"toe.{x}"), (f"toe.{x}", f"toe.{x}")]
        for _, rf in RIGIFY_FINGERS:
            controls += [(f"{rf}.0{i}.{x}", f"{rf}.0{i}.{x}") for i in (1, 2, 3)]
    controls = [(c, O + o) for c, o in controls if c in TB and O + o in mapped]
    if not any(c == "torso" for c, _ in controls):
        raise RuntimeError("Rigify rig has no 'torso' control.")
    return dict(kind="RIGIFY", label="Rigify", prefix=O, hip=O + "spine",
                lthigh=O + "thigh.L", rthigh=O + "thigh.R", map=pairs, skipped=skipped,
                legs=legs, twist=[], clav=_clavicles(pairs, ("LeftShoulder", "RightShoulder")),
                spine=[O + n for n in ("spine.001", "spine.002", "spine.003", "spine.004")],
                feet=[n for lg in legs for n in lg[3:5]], vparent=vparent, controls=controls,
                root_ctrl="torso", fk_switch=[(n, "IK_FK", 1.0) for n in RIGIFY_IK_FK],
                ik_limbs=rigify_ik_limbs(TB, mapped))


def rigify_ik_limbs(TB, mapped):
    """IK controls of each limb the rig has: `end` places the hand/foot, `pole` or the roll of
    `base` aims the elbow/knee, `still` are extra foot/wrist controls that must stay at rest."""
    out = []
    for x in ("L", "R"):
        for up, low, tip, toe in (("upper_arm", "forearm", "hand", None), ("thigh", "shin", "foot", "toe")):
            org = tuple(f"ORG-{n}.{x}" for n in (up, low, tip))
            end, base = f"{tip}_ik.{x}", f"{up}_ik.{x}"
            if end not in TB or base not in TB or f"{up}_parent.{x}" not in TB or not mapped.issuperset(org):
                continue
            pole = f"{up}_ik_target.{x}"
            toe_ctrl, toe_org = (f"{toe}_ik.{x}", f"ORG-{toe}.{x}") if toe else (None, None)
            out.append(dict(org=org, end=end, base=base, switch=f"{up}_parent.{x}",
                            chain=[n for n in (base, f"MCH-{low}_ik.{x}") if n in TB],
                            pole=pole if pole in TB else None,
                            toe=(toe_ctrl, toe_org) if toe and toe_ctrl in TB and toe_org in mapped else None,
                            still=[n for n in (f"foot_heel_ik.{x}", f"foot_spin_ik.{x}", f"hand_ik_wrist.{x}")
                                   if n in TB and n.startswith(tip)]))
    return out


MIXAMO_RIG_SWITCH = ("Ctrl_Hand_IK_Left", "Ctrl_Hand_IK_Right", "Ctrl_Foot_IK_Left", "Ctrl_Foot_IK_Right")


def is_mixamo_rig(TB):
    return "Ctrl_Master" in TB and "Ctrl_Hips" in TB and mixamo_prefix(TB) is not None


def mixamo_rig_profile(TB):
    """Control rig made by the Mixamo Rig add-on: the mixamorig: bones copy the Ctrl_* bones
    through constraints, so the motion is solved on the mixamorig: bones (as for a plain
    Mixamo rig) and then baked onto the FK controls (see bake_controls)."""
    if not is_mixamo_rig(TB):
        raise RuntimeError("Target has no 'Ctrl_Master' / 'Ctrl_Hips' controls; it is not a Mixamo Rig control rig.")
    prof = mixamo_profile(TB)
    p = prof["prefix"]
    # FK control <- mixamorig bone whose rest-relative rotation it receives.
    # Ctrl_Hips also carries the hip translation.
    controls = [("Ctrl_Hips", "Hips"), ("Ctrl_Spine", "Spine"), ("Ctrl_Spine1", "Spine1"),
                ("Ctrl_Spine2", "Spine2"), ("Ctrl_Neck", "Neck"), ("Ctrl_Head", "Head")]
    for s in ("Left", "Right"):
        controls += [(f"Ctrl_Shoulder_{s}", f"{s}Shoulder"), (f"Ctrl_Arm_FK_{s}", f"{s}Arm"),
                     (f"Ctrl_ForeArm_FK_{s}", f"{s}ForeArm"), (f"Ctrl_Hand_FK_{s}", f"{s}Hand"),
                     (f"Ctrl_UpLeg_FK_{s}", f"{s}UpLeg"), (f"Ctrl_Leg_FK_{s}", f"{s}Leg"),
                     (f"Ctrl_Foot_FK_{s}", f"{s}Foot"), (f"Ctrl_Toe_FK_{s}", f"{s}ToeBase")]
        for f, _ in FINGERS:
            controls += [(f"Ctrl_{f}{i}_{s}", f"{s}Hand{f}{i}") for i in (1, 2, 3)]
    mapped = {t for _, t, _, _ in prof["map"]}
    controls = [(c, p + o) for c, o in controls if c in TB and p + o in mapped]
    prof.update(kind="MIXAMO_RIG", label="Mixamo Rig (FK controls)", controls=controls,
                root_ctrl="Ctrl_Hips",
                fk_switch=[(n, "ik_fk_switch", 1.0) for n in MIXAMO_RIG_SWITCH])
    return prof


def detect_kind(obj):
    if obj is None or obj.type != "ARMATURE":
        return None
    TB = obj.data.bones
    if "CC_Base_Hip" in TB:
        return "CC3"
    if is_rigify(TB):
        return "RIGIFY"
    if is_mixamo_rig(TB):
        return "MIXAMO_RIG"
    if mixamo_prefix(TB) is not None:
        return "MIXAMO"
    return None


def get_profile(obj, kind):
    kind = detect_kind(obj) if kind == "AUTO" else kind
    if kind == "CC3":
        return cc3_profile(obj.data.bones)
    if kind == "MIXAMO":
        return mixamo_profile(obj.data.bones)
    if kind == "MIXAMO_RIG":
        return mixamo_rig_profile(obj.data.bones)
    if kind == "RIGIFY":
        return rigify_profile(obj.data.bones)
    raise RuntimeError("Could not recognise the target rig. "
                       "Choose Bone CC3, Bone Mixamo, RIG Mixamo or RIG CC3 Rigify explicitly.")


def source_status(obj):
    if obj is None:
        return False, "Pick the RGB MoCap baked armature"
    if obj.type != "ARMATURE":
        return False, "Not an armature"
    miss = [n for n in SOURCE_REQUIRED if n not in obj.data.bones]
    if miss:
        return False, f"Missing RGB MoCap bones: {', '.join(miss[:3])}..."
    act = obj.animation_data.action if obj.animation_data else None
    if act is None:
        return False, "No baked action on this armature"
    f0, f1 = act.frame_range
    return True, f"{act.name}  ({int(math.floor(f0))}-{int(math.ceil(f1))})"


# =====================================================================  math helpers
def gaussian(vals, sigma):
    if sigma <= 0:
        return list(vals)
    r = max(1, int(3 * sigma))
    w = [math.exp(-(i * i) / (2 * sigma * sigma)) for i in range(-r, r + 1)]
    n = len(vals)
    out = []
    for i in range(n):
        acc = ws = 0.0
        for j, wj in enumerate(w):
            k = min(max(i + j - r, 0), n - 1)
            acc += vals[k] * wj
            ws += wj
        out.append(acc / ws)
    return out


def twist_y(q):
    t = Quaternion((q.w, 0.0, q.y, 0.0))
    if t.magnitude < 1e-9:
        return 0.0
    t.normalize()
    return 2.0 * math.atan2(t.y, t.w)


def unwrap(vals):
    out = []
    for v in vals:
        if out:
            while v - out[-1] > math.pi:
                v -= 2 * math.pi
            while v - out[-1] < -math.pi:
                v += 2 * math.pi
        out.append(v)
    return out


def body_frame(obj, B, lthigh, rthigh):
    """(left, forward, up) columns in armature space; up = world +Z."""
    up = (obj.matrix_world.to_3x3().inverted() @ Vector((0.0, 0.0, 1.0))).normalized()
    left = B[lthigh].head_local - B[rthigh].head_local
    left = (left - up * left.dot(up)).normalized()
    fwd = up.cross(left).normalized()
    return Matrix((left, fwd, up)).transposed(), up


# Finger joint ranges in degrees, relative to the target's rest pose:
# (most extension, most flexion, most sideways bend either way). Sideways is measured
# against the knuckle line, and curling fingers converge toward the thumb, so the sideways
# ranges are generous: only clearly impossible bends are corrected.
FINGER_LIMITS = ((-35.0, 90.0, 35.0),     # knuckle (MCP); flexion per finger below
                 (-10.0, 110.0, 25.0),    # middle joint (PIP)
                 (-30.0, 80.0, 25.0))     # tip joint (DIP)
MCP_FLEX = {"Index": 90.0, "Middle": 95.0, "Ring": 100.0, "Pinky": 105.0}


def _joint_basis(p, lat):
    """Orthonormal (forward p, palm-side d, lateral l) for a finger joint whose parent segment
    points along p; lat is the hand's knuckle line (index -> pinky), which stays close to the
    hinge axis of every finger joint however far the finger curls."""
    l = (lat - p * lat.dot(p)).normalized()
    return p, l.cross(p), l


def _joint_angles(p, c, lat):
    p, d, l = _joint_basis(p, lat)
    return math.atan2(c.dot(d), c.dot(p)), math.asin(max(-1.0, min(1.0, c.dot(l))))


def _joint_dir(p, lat, flex, side):
    p, d, l = _joint_basis(p, lat)
    return (p * math.cos(flex) + d * math.sin(flex)) * math.cos(side) + l * math.sin(side)


def finger_limiter(TB, prof):
    """{target finger bone: (chain, joint index)} for the index-to-pinky chains, with each
    joint's rest angles, used to keep tracked fingers inside natural ranges (FINGER_LIMITS).
    Directions are kept in the hand bone's / each finger bone's own axes so they follow the
    solved pose."""
    s2t = {s: t for s, t, _, _ in prof["map"]}
    out = {}
    for side in ("Left", "Right"):
        hand = s2t.get(f"{side}Hand")
        fing = {f: [s2t.get(f"{side}Hand{f}{i}") for i in (1, 2, 3)]
                for f in ("Index", "Middle", "Ring", "Pinky")}
        fing = {f: b for f, b in fing.items() if all(x in TB for x in b if x) and all(b)}
        if hand not in TB or "Index" not in fing or "Pinky" not in fing:
            continue
        h3 = TB[hand].matrix_local.to_3x3()
        h3i = h3.inverted()
        w = TB[hand].head_local
        mi, mp = TB[fing["Index"][0]].head_local, TB[fing["Pinky"][0]].head_local
        n = (mi - w).cross(mp - w)
        palm = (n if side == "Right" else -n).normalized()     # toward the palm
        lat = (mp - mi).normalized()
        fwd = (TB[fing.get("Middle", fing["Index"])[0]].head_local - w).normalized()
        if lat.cross(fwd).dot(palm) < 0:        # make lateral x forward point to the palm
            lat = -lat
        lat_l = h3i @ lat
        for f, bones in fing.items():
            segs = []
            for j, b in enumerate(bones):
                nxt = TB[bones[j + 1]].head_local if j < 2 else TB[b].tail_local
                segs.append((TB[b].matrix_local.to_3x3().inverted() @ (nxt - TB[b].head_local)).normalized())
            meta = (h3i @ (TB[bones[0]].head_local - w)).normalized()
            ch = dict(hand=hand, bones=bones, segs=segs, meta=meta, lat=lat_l, rest=[], finger=f)
            for j, b in enumerate(bones):
                p = (h3 @ meta) if j == 0 else TB[bones[j - 1]].matrix_local.to_3x3() @ segs[j - 1]
                c = TB[b].matrix_local.to_3x3() @ segs[j]
                ch["rest"].append(_joint_angles(p.normalized(), c.normalized(), lat))
            for j, b in enumerate(bones):
                out[b] = (ch, j)
    return out


def limit_finger(desired, n, flim, Mw):
    """Rotate a solved finger bone (armature-space 3x3 `desired`) back inside its joint range.
    Its children keep their own solved directions, so curl the tracker put on an impossible
    joint moves to the next joint and the fingertip keeps pointing the same way.
    Returns (desired, clamped)."""
    ch, j = flim[n]
    if ch["hand"] not in Mw:
        return desired, False
    h3 = Mw[ch["hand"]].to_3x3()
    lat = (h3 @ ch["lat"]).normalized()
    if j == 0:
        p = h3 @ ch["meta"]
    else:
        prev = ch["bones"][j - 1]
        if prev not in Mw:
            return desired, False
        p = Mw[prev].to_3x3() @ ch["segs"][j - 1]
    p = p.normalized()
    c = (desired @ ch["segs"][j]).normalized()
    flex, side = _joint_angles(p, c, lat)
    rf, rs = ch["rest"][j]
    lo, hi, sm = FINGER_LIMITS[j]
    if j == 0:
        hi = MCP_FLEX.get(ch["finger"], hi)
    lo, hi, sm = math.radians(lo), math.radians(hi), math.radians(sm)
    flex2 = min(max(flex, rf + lo), rf + hi)
    side2 = min(max(side, rs - sm), rs + sm)
    if flex2 == flex and side2 == side:
        return desired, False
    c2 = _joint_dir(p, lat, flex2, side2)
    return c.rotation_difference(c2).to_matrix() @ desired, True


def snap_axes(C, max_deg=10.0):
    cols = []
    for j in range(3):
        col = [C[i][j] for i in range(3)]
        i = max(range(3), key=lambda r: abs(col[r]))
        v = Vector((0.0, 0.0, 0.0))
        v[i] = 1.0 if col[i] > 0 else -1.0
        cols.append(v)
    R = Matrix(cols).transposed()
    if abs(R.determinant() - 1.0) > 1e-6:
        return C
    return R if math.degrees((R.transposed() @ C).to_quaternion().angle) <= max_deg else C


def axis_conversion(S, T, prof):
    Fs, up_s = body_frame(S, S.data.bones, "LeftUpLeg", "RightUpLeg")
    Ft, up_t = body_frame(T, T.data.bones, prof["lthigh"], prof["rthigh"])
    return snap_axes(Ft @ Fs.transposed()), up_s, up_t


def _fcurve(act, obj, path, idx, group):
    if hasattr(act, "fcurve_ensure_for_datablock"):          # Blender 4.4+
        return act.fcurve_ensure_for_datablock(obj, path, index=idx, group_name=group)
    return act.fcurves.new(path, index=idx, action_group=group)


# =====================================================================  core
def _reassign_action(obj, act):
    """Re-assign the action after its curves were written, so the dependency graph picks them
    up (it does not when the action was evaluated while still empty)."""
    ad = obj.animation_data
    slot = getattr(ad, "action_slot", None)
    ad.action = None
    ad.action = act
    if slot is not None and getattr(ad, "action_slot", None) is None:
        ad.action_slot = slot


def _slot_fcurves(obj):
    """F-curves of the object's action for its assigned slot (layered actions) or the legacy list."""
    ad = obj.animation_data
    act = ad.action
    slot = getattr(ad, "action_slot", None)
    if hasattr(act, "layers") and slot is not None:
        out = []
        for layer in act.layers:
            for strip in layer.strips:
                cb = strip.channelbag(slot)
                if cb:
                    out += list(cb.fcurves)
        return out
    return list(act.fcurves)


def direct_poses(S):
    """Return a function frame -> {bone: armature-space pose matrix} that reads the source
    action's F-curves directly, so a frame costs no scene evaluation (changing the scene
    frame re-evaluates every object, ~40 ms in a character scene). Returns None when the
    source needs Blender's own evaluation: constraints, drivers, NLA, partial action
    influence, axis-angle rotation or non-default bone inheritance."""
    ad = S.animation_data
    if (ad is None or ad.action is None or len(ad.drivers) or S.data.pose_position != "POSE"
            or any(not t.mute for t in ad.nla_tracks)
            or getattr(ad, "action_influence", 1.0) < 1.0
            or getattr(ad, "action_blend_type", "REPLACE") != "REPLACE"):
        return None
    for pb in S.pose.bones:
        b = pb.bone
        if (any(not c.mute for c in pb.constraints) or pb.rotation_mode == "AXIS_ANGLE"
                or not b.use_inherit_rotation or b.inherit_scale != "FULL" or not b.use_local_location):
            return None
    curves = {}
    for fc in _slot_fcurves(S):
        if not fc.mute:
            curves[(fc.data_path, fc.array_index)] = fc
    order = []

    def walk(b):
        order.append(b)
        for c in b.children:
            walk(c)
    for b in S.data.bones:
        if b.parent is None:
            walk(b)
    chans = []
    for b in order:
        pb = S.pose.bones[b.name]
        quat = pb.rotation_mode == "QUATERNION"
        rot_path = "rotation_quaternion" if quat else "rotation_euler"
        spec = []
        for path, cur in (("location", pb.location), (rot_path, pb.rotation_quaternion if quat
                                                       else pb.rotation_euler), ("scale", pb.scale)):
            spec.append([curves.get((f'pose.bones["{b.name}"].{path}', i)) or float(cur[i])
                         for i in range(len(cur))])
        rest = (b.parent.matrix_local.inverted() @ b.matrix_local) if b.parent else b.matrix_local.copy()
        chans.append((b.name, b.parent.name if b.parent else None, rest, quat, pb.rotation_mode, spec))

    def ev(v, f):
        return v if isinstance(v, float) else v.evaluate(f)

    def at(f):
        out = {}
        for name, parent, rest, quat, mode, (loc, rot, scl) in chans:
            r = [ev(v, f) for v in rot]
            rot_m = Quaternion(r).normalized() if quat else Euler(r, mode).to_quaternion()
            basis = Matrix.LocRotScale(Vector([ev(v, f) for v in loc]), rot_m,
                                       Vector([ev(v, f) for v in scl]))
            out[name] = (out[parent] @ rest if parent else rest) @ basis
        return out
    return at


def _rot_close(m4, q, tol=1e-5):
    """True when the rotation of the 4x4 matrix m4 equals the quaternion q (entry-wise)."""
    a, b = m4.to_3x3().normalized(), q.to_matrix()
    return all(abs(a[i][j] - b[i][j]) < tol for i in range(3) for j in range(3))


def _control_levels(T, ctrl):
    """Group the controls so each group only depends on controls in earlier groups.

    A control depends on another when the other is reached by following bone parents and
    constraint targets through the rig's helper bones (MCH/ORG/DEF). Every group costs one
    full rig evaluation per frame, so grouping by real dependency (Rigify: 7 groups) instead
    of by depth in the bone tree (15) halves the evaluations. Falls back to the tree depth
    when the dependencies form a cycle."""
    PB, TB = T.pose.bones, T.data.bones
    names = {c for c, _ in ctrl}

    def reach(c):
        seen, stack = set(), [c]
        while stack:
            pb = PB[stack.pop()]
            nxt = [pb.parent.name] if pb.parent else []
            for con in pb.constraints:
                if con.mute:
                    continue
                for t in (list(getattr(con, "targets", None) or []) or [con]):
                    if getattr(t, "target", None) == T and getattr(t, "subtarget", ""):
                        nxt.append(t.subtarget)
                if getattr(con, "pole_target", None) == T and getattr(con, "pole_subtarget", ""):
                    nxt.append(con.pole_subtarget)
            for x in nxt:
                if x not in seen and x in PB:
                    seen.add(x)
                    stack.append(x)
        return seen
    deps = {c: (reach(c) & names) - {c} for c in names}
    lvl = {c: 0 for c in names}
    for _ in range(len(names) + 1):
        new = {c: max((lvl[d] + 1 for d in deps[c]), default=0) for c in names}
        if new == lvl:
            break
        lvl = new
    else:                                       # cycle: order by depth in the bone tree
        def depth(n):
            b, d = TB[n], 0
            while b.parent:
                b, d = b.parent, d + 1
            return d
        lvl = {c: depth(c) for c in names}
    groups = {}
    for c, o in ctrl:
        groups.setdefault(lvl[c], []).append((c, o))
    return [groups[d] for d in sorted(groups)]


def _limb_frame(axis, side):
    """Rotation whose Y is the limb's line (shoulder to wrist, hip to ankle) and whose Z is the
    part of `side` at right angles to it (where the elbow or knee points)."""
    y = axis.normalized()
    z = (side - y * side.dot(y)).normalized()
    return Matrix((y.cross(z), y, z)).transposed()


class _IKLimb:
    """Poses one limb's IK controls so the limb matches the FK pose the rig is in.

    IK bends a limb as a hinge, so shoulder, elbow, wrist and hand (hip, knee, ankle and foot)
    match the FK pose, while the roll of the upper and lower bone follows the bend."""

    def __init__(self, T, spec):
        # Call with every control at rest and the rig evaluated.
        PB, TB = T.pose.bones, T.data.bones
        self.PB, self.spec = PB, spec
        a, b, c = (TB[n].head_local.copy() for n in spec["org"])
        self.end_rest = PB[spec["end"]].matrix.to_3x3().normalized()
        self.end_off = PB[spec["end"]].matrix.translation - c
        self.org_inv = {n: TB[n].matrix_local.to_3x3().normalized().inverted() for n in spec["org"]}
        # The base control before IK bends it: its parent's pose and its own rest offset.
        base = TB[spec["base"]]
        rest = ((PB[base.parent.name].matrix @ base.parent.matrix_local.inverted() @ base.matrix_local)
                if base.parent else base.matrix_local).to_3x3().normalized()
        # Where the elbow/knee points at rest: at the pole control, else along the rest bend.
        axis = c - a
        side = (PB[spec["pole"]].matrix.translation if spec["pole"] else b) - b
        side -= axis * side.dot(axis) / axis.length_squared
        if side.length < 1e-4 * axis.length:
            side = b - a - axis * (b - a).dot(axis) / axis.length_squared
        self.length = (b - a).length + (c - b).length
        self.side = side.normalized() if side.length > 1e-6 * self.length else rest.col[2].copy()
        self.pole_dist = max((PB[spec["pole"]].matrix.translation - b).length if spec["pole"] else 0.0,
                             0.5 * self.length)
        self.base_rest = _limb_frame(axis, self.side).inverted() @ rest
        if spec["toe"]:
            ctrl, org = spec["toe"]
            self.toe_rest = TB[org].matrix_local.to_3x3().normalized().inverted() \
                @ PB[ctrl].matrix.to_3x3().normalized()

    def set_end(self):
        PB, spec = self.PB, self.spec
        up, low, tip = spec["org"]
        self.a, self.b, self.c = (PB[n].matrix.translation.copy() for n in spec["org"])
        turn = {n: PB[n].matrix.to_3x3().normalized() @ self.org_inv[n] for n in (up, tip)}
        PB[spec["end"]].matrix = Matrix.LocRotScale(
            self.c + turn[tip] @ self.end_off, (turn[tip] @ self.end_rest).to_quaternion(), None)
        # Aim at the elbow/knee itself. A nearly straight limb has no clear bend direction (it
        # would spin with tracking noise), so there it fades to where the upper bone's roll points.
        axis = self.c - self.a
        bend = self.b - self.a
        bend -= axis * bend.dot(axis) / max(axis.length_squared, 1e-12)
        rolled = turn[up] @ self.side
        rolled -= axis * rolled.dot(axis) / max(axis.length_squared, 1e-12)
        w = min(max((bend.length / self.length - 0.01) / 0.05, 0.0), 1.0)
        w = w * w * (3.0 - 2.0 * w)
        aim = bend.normalized() * w + rolled.normalized() * (1.0 - w)
        self.aim = (aim if aim.length > 1e-3 else rolled).normalized()

    def set_rest(self):
        """The controls that hang from the end control; call after the rig is evaluated again."""
        PB, spec = self.PB, self.spec
        base = PB[spec["base"]]
        self.roll = (_limb_frame(self.c - self.a, self.aim) @ self.base_rest).to_quaternion()
        base.matrix = Matrix.LocRotScale(base.matrix.translation, self.roll, None)
        base.location = (0.0, 0.0, 0.0)
        if spec["pole"]:
            pole = PB[spec["pole"]]
            pole.matrix = Matrix.LocRotScale(self.b + self.aim * self.pole_dist,
                                             pole.matrix.to_quaternion(), None)
        if spec["toe"]:
            ctrl, org = spec["toe"]
            q = (PB[org].matrix.to_3x3().normalized() @ self.toe_rest).to_quaternion()
            PB[ctrl].matrix = Matrix.LocRotScale(PB[ctrl].matrix.translation, q, None)
            PB[ctrl].location = (0.0, 0.0, 0.0)

    def fix_roll(self):
        """Without a pole target the solver bends a little beside the base control's plane: turn
        the control by the angle the elbow/knee is off. Call after the rig is evaluated again."""
        chain = self.spec["chain"]
        if len(chain) < 2:
            return
        axis = (self.c - self.a).normalized()
        got = self.PB[chain[1]].matrix.translation - self.a
        got -= axis * got.dot(axis)
        if got.length < 1e-3 * self.length:
            return
        off = math.atan2(got.cross(self.aim).dot(axis), got.dot(self.aim))
        self.roll = Quaternion(axis, off) @ self.roll
        base = self.PB[self.spec["base"]]
        base.matrix = Matrix.LocRotScale(base.matrix.translation, self.roll, None)
        base.location = (0.0, 0.0, 0.0)


def bake_controls(T, prof, mats, write, cfg, progress=None):
    """Key the FK controls of a control rig (Rigify, Mixamo Rig) so the bones they drive follow
    the solved rotations in `mats` ([(armature-space 3x3 per solved bone, hip position)] per
    frame).

    Each control gets its driven bone's rotation from rest, applied in armature space; the rig
    itself (MCH chains, constraints, follow options) is evaluated by Blender, so every control
    is set after the controls it depends on (one rig evaluation per level), with a second
    pass only on frames where a control is not exact after the first. The root control's pivot need not be the
    pelvis (Rigify hangs it below the torso pivot), so the root control is then moved until
    the solved hip bone sits on the solved hip position.

    With limb_mode IK (Rigify), the IK controls of the arms and legs are then matched to that FK
    pose and keyed too, and the limbs are left switched to IK. The FK keys stay, so the rig's
    IK-FK sliders work in both directions."""
    vl = bpy.context.view_layer
    PB, TB = T.pose.bones, T.data.bones
    ctrl = [(c, o) for c, o in prof["controls"] if o in mats[0][0]]
    names = {c for c, _ in ctrl}
    ik_specs = prof.get("ik_limbs", []) if cfg.get("limb_mode", "FK") == "IK" else []
    if cfg.get("limb_mode", "FK") == "IK" and "ik_limbs" in prof and not ik_specs:
        raise RuntimeError("This Rigify rig has no IK controls for the arms and legs. Set Limbs to FK.")
    ik_rot = [n for sp in ik_specs for n in (sp["end"], sp["base"], sp["toe"] and sp["toe"][0]) if n]
    ik_loc = [n for sp in ik_specs for n in (sp["end"], sp["pole"]) if n]
    ik_set = set(ik_rot) | set(ik_loc) | {n for sp in ik_specs for n in sp["still"]}
    hip = prof["hip"]
    root = prof["root_ctrl"]

    levels = _control_levels(T, ctrl)

    fk = []
    for n, prop, value in prof["fk_switch"]:    # switch the limbs to FK
        pb = PB.get(n)
        if pb is not None and prop in pb.keys():
            pb[prop] = value
            fk.append(f"{prop} = {value:g}")
    use_pole = bool(cfg.get("ik_pole", True))
    for sp in ik_specs:
        pb = PB[sp["switch"]]
        if "pole_vector" in pb.keys():
            pb["pole_vector"] = type(pb["pole_vector"])(use_pole and bool(sp["pole"]))
        # Rigify's stretchy IK also squashes: it shortens a limb it could bend, which moves the
        # elbow or knee by centimetres. Without stretch the limb keeps its length.
        stretch = bool(cfg.get("ik_stretch", False))
        if "IK_Stretch" in pb.keys():
            pb["IK_Stretch"] = type(pb["IK_Stretch"])(stretch)
        for n in sp["chain"]:
            if not stretch:
                PB[n].ik_stretch = 0.0
            elif PB[n].ik_stretch == 0.0:
                PB[n].ik_stretch = 0.1          # Rigify's own value
    if ik_specs:
        T.update_tag()
    kept = {} if cfg["reset_other"] else {pb.name: pb.matrix_basis.copy() for pb in PB
                                              if pb.name not in names and pb.name not in ik_set}
    for pb in PB:
        pb.matrix_basis = Matrix.Identity(4)
    meshes = [o for o in bpy.data.objects if o.type == "MESH"
              and any(md.type == "ARMATURE" and md.object == T for md in o.modifiers)]
    mods = [(md, md.show_viewport) for o in meshes for md in o.modifiers if md.type == "ARMATURE"]
    vals = {c: [] for c in [*names, *ik_rot]}
    tloc = []
    lvals = {c: [] for c in ik_loc}
    try:
        for md, _ in mods:                      # skip mesh deformation while solving (speed)
            md.show_viewport = False
        vl.update()
        crest = {c: PB[c].matrix.to_3x3().normalized() for c in names}
        ik = [_IKLimb(T, sp) for sp in ik_specs]
        orest_inv = {o: TB[o].matrix_local.to_3x3().normalized().inverted() for _, o in ctrl}
        torso, org = PB[root], PB[hip]
        t_rest, h_rest = torso.matrix.translation.copy(), TB[hip].head_local.copy()
        tol = 1e-6 * max(TB[hip].head_local.length, 1.0)
        for n, mb in kept.items():
            PB[n].matrix_basis = mb
        prev = {}
        offset = Vector()                       # root correction of the previous frame
        updates = second = 0
        for i, (W, hip_pos) in enumerate(mats):
            D = {o: W[o] @ orest_inv[o] for o in orest_inv}
            Rt = (D[hip] @ crest[root]).to_quaternion()
            want = {c: (D[o] @ crest[c]).to_quaternion() for c, o in ctrl}
            t_loc = t_rest + (hip_pos - h_rest) + offset
            for p_ in range(2):
                for grp in levels:
                    for c, o in grp:
                        pb = PB[c]
                        loc = t_loc if c == root else pb.matrix.translation.copy()
                        pb.matrix = Matrix.LocRotScale(loc, want[c], None)
                    vl.update()
                    updates += 1
                # A second pass only matters when a control moved after it was set (a
                # dependency the level order missed); skip it when every control is exact.
                if p_ == 0 and all(_rot_close(PB[c].matrix, want[c]) for c in names):
                    break
                second += p_ == 0
            for _ in range(4):
                e = org.head - hip_pos
                if e.length < tol:
                    break
                t_loc = t_loc - e
                torso.matrix = Matrix.LocRotScale(t_loc, Rt, None)
                vl.update()
                updates += 1
            offset = t_loc - (t_rest + (hip_pos - h_rest))
            if ik:
                for limb in ik:
                    limb.set_end()
                vl.update()
                updates += 1
                for limb in ik:
                    limb.set_rest()
                loose = [limb for limb in ik if not (use_pole and limb.spec["pole"])]
                for _ in range(2 if loose else 0):
                    vl.update()
                    updates += 1
                    for limb in loose:
                        limb.fix_roll()
                for c in ik_loc:
                    lvals[c].append(tuple(PB[c].location))
            for c in vals:
                pb = PB[c]
                if pb.rotation_mode == "QUATERNION":
                    v = pb.rotation_quaternion.copy()
                    if c in prev and prev[c].dot(v) < 0:
                        v.negate()
                elif pb.rotation_mode == "AXIS_ANGLE":
                    pb.rotation_mode = "QUATERNION"
                    v = pb.rotation_quaternion.copy()
                else:
                    v = pb.rotation_euler.copy()
                    if c in prev:
                        v.make_compatible(prev[c])
                prev[c] = v
                vals[c].append(tuple(v))
            tloc.append(tuple(torso.location))
            if progress:
                progress(0.95 * (i + 1) / len(mats))
    finally:
        for md, v in mods:
            md.show_viewport = v
    for c in sorted(vals):
        path = "rotation_quaternion" if PB[c].rotation_mode == "QUATERNION" else "rotation_euler"
        for j in range(len(vals[c][0])):
            write(f'pose.bones["{c}"].{path}', j, [v[j] for v in vals[c]], c)
    for j in range(3):
        write(f'pose.bones["{root}"].location', j, [v[j] for v in tloc], root)
    for c in ik_loc:
        for j in range(3):
            write(f'pose.bones["{c}"].location', j, [v[j] for v in lvals[c]], c)
    out = {"controls keyed": len(names | set(ik_rot) | set(ik_loc)),
           "rig updates": f"{updates / max(len(mats), 1):.1f}/frame ({len(levels)} levels, "
                          f"2nd pass on {second} frames)"}
    if fk:
        out["limbs"] = f"FK ({fk[0]})"
    if ik:
        poles = sum(bool(use_pole and sp["pole"]) for sp in ik_specs)
        for sp in ik_specs:                     # the limbs were solved in FK; now show the IK
            PB[sp["switch"]]["IK_FK"] = 0.0
        T.update_tag()
        out["limbs"] = f"IK ({len(ik)} limbs, {poles} with pole targets; FK keyed too)"
    return out


def retarget(S, T, prof, cfg, progress=None):
    SB, TB = S.data.bones, T.data.bones
    M = prof["map"]
    missing = [x[0] for x in M if x[0] not in SB]
    if missing:
        raise RuntimeError(f"Source bones missing: {missing}")
    t2s = {t: s for s, t, _, _ in M}
    C, up_s, up_t = axis_conversion(S, T, prof)
    Ci = C.transposed()

    # Solve hierarchy: the armature's own, or (Rigify) the metarig hierarchy of the ORG bones,
    # whose real parents are tweak/MCH bones.
    vparent = prof.get("vparent")
    if vparent is not None:
        def parent_of(name):
            return vparent.get(name)
    else:
        def parent_of(name):
            p = TB[name].parent
            return p.name if p else None

    def mapped_parent(name):
        p = parent_of(name)
        while p and p not in t2s:
            p = parent_of(p)
        return p

    # Spine: the RGB MoCap spine joints are spaced and curved differently from the target's
    # (segments of 5 vs 9 cm, up to ~28 deg apart at rest). Copying each segment's direction
    # forces that kinked curve onto the target, so by default the spine keeps the target's
    # own rest curve and adds only each source bone's rotation from its rest.
    spine_rest = set(prof.get("spine", [])) if cfg.get("spine_mode", "REST") == "REST" else set()
    # Feet: the RGB MoCap foot (ankle -> ball) points ~25 deg down at rest, Mixamo's ~41 deg
    # and CC3's ~14 deg. Copying its direction tilts the target foot by the difference
    # (Mixamo: ball and toes lifted; CC3: heel lifted), so feet and toes keep the target's
    # rest pitch and add only the source's rotation from its rest.
    if cfg.get("foot_mode", "REST") == "REST":
        spine_rest |= set(prof.get("feet", []))
    # Legs: the RGB MoCap knee joints sit wider than the hip and ankle joints, so its rest legs
    # bow 9-14 deg at the knee seen from the front, while CC3, Mixamo and Rigify legs are
    # straight. Copying the thigh and shin directions bends the target leg into that bow, so
    # by default thighs and shins keep the target's rest line and add only the source's
    # rotation from its rest.
    if cfg.get("leg_mode", "REST") == "REST":
        spine_rest |= {n for lg in prof["legs"] for n in lg[1:3]}

    align = {}
    for s, t, sc, tc in M:
        if t in spine_rest:
            align[t] = Matrix.Identity(3)
        elif sc:
            ds = C @ (SB[sc].head_local - SB[s].head_local).normalized()
            dt = (TB[tc].head_local - TB[t].head_local).normalized()
            align[t] = dt.rotation_difference(ds).to_matrix()
        else:
            mp = mapped_parent(t)
            align[t] = align[mp] if mp else Matrix.Identity(3)
    src_rest_inv = {s: SB[s].matrix_local.to_3x3().inverted() for s, _, _, _ in M}
    tgt_ref = {t: align[t] @ TB[t].matrix_local.to_3x3() for _, t, _, _ in M}

    # Shoulders. Copying the clavicle's direction is right when both rigs put the clavicle
    # in the same place anatomically. Mixamo's Shoulder bone starts at the neck, so its rest
    # direction is ~35-40 deg lower than the RGB MoCap collar: copying the direction makes
    # the character shrug. "REST" keeps the target's own rest elevation and adds only how
    # far the source collar moved from its rest (left/right rest averaged, because the
    # fitted source rest is often asymmetric).
    mode = cfg.get("shoulder_mode", "AUTO")
    if mode == "AUTO":
        mode = "REST" if prof["kind"] in ("MIXAMO", "MIXAMO_RIG", "RIGIFY") else "DIRECTION"
    lift_extra = cfg.get("shoulder_lift", 0.0)

    def elev(v, up):
        return math.asin(max(-1.0, min(1.0, v.normalized().dot(up))))
    clav = prof.get("clav", [])
    clav_lift = {}
    if clav:
        src_mean = sum(elev(SB[sc_].head_local - SB[s].head_local, up_s)
                       for s, _, sc_, _ in clav) / len(clav)
        for _, t, _, tc in clav:
            rest_off = elev(TB[tc].head_local - TB[t].head_local, up_t) - src_mean
            clav_lift[t] = (rest_off if mode == "REST" else 0.0) + lift_extra
    clav_dir = {t: TB[t].matrix_local.to_3x3().inverted() @ (TB[tc].head_local - TB[t].head_local)
                for _, t, _, tc in clav}
    tgt_rest3_inv = {t: TB[t].matrix_local.to_3x3().inverted() for t in clav_lift}

    rigify = bool(prof.get("controls"))         # control rig: bake onto its FK controls
    if vparent is not None:
        def depth(n):
            d = 0
            while parent_of(n):
                n, d = parent_of(n), d + 1
            return d
        order = sorted(t2s, key=depth)
    else:
        order = []

        def walk(b):
            order.append(b.name)
            for c in b.children:
                walk(c)
        for b in TB:
            if b.parent is None:
                walk(b)
    rest_rel = {n: (TB[parent_of(n)].matrix_local.inverted() @ TB[n].matrix_local) if parent_of(n)
                else TB[n].matrix_local.copy() for n in order}

    twist_bones = {n for spec in prof["twist"] for n in spec[2:4]} if cfg["twist"] else set()
    keyed = set(t2s) | twist_bones
    # Pose of bones this tool does not key (rest, or the current pose if kept).
    U = {pb.name: (Matrix.Identity(4) if cfg["reset_other"] else pb.matrix_basis.copy())
         for pb in T.pose.bones if pb.name not in keyed and pb.name in rest_rel}
    for n in twist_bones:
        U[n] = Matrix.Identity(4)

    hip_t = prof["hip"]
    k = TB[hip_t].head_local.dot(up_t) / SB["Hips"].head_local.dot(up_s)   # incl. unit conversion
    src_hip0, tgt_hip0 = SB["Hips"].head_local.copy(), TB[hip_t].head_local.copy()

    sc = bpy.context.scene
    act_src = S.animation_data.action
    if cfg["use_source_range"]:
        f0, f1 = int(math.floor(act_src.frame_range[0])), int(math.ceil(act_src.frame_range[1]))
    else:
        f0, f1 = cfg["frame_start"], cfg["frame_end"]
    if f1 < f0:
        raise RuntimeError("Frame end is before frame start.")
    frames = list(range(f0, f1 + 1))

    legs = [lg for lg in prof["legs"] if all(n in TB for n in lg[1:])]
    keep_mw = set()
    for _, th, ca, fo, to in legs:
        keep_mw |= {th, ca, fo, to, parent_of(th)}
    keep_mw.discard(None)
    foot_src = [n for s, *_ in legs for n in (f"{s}Foot", f"{s}ToeBase")]
    frame_before = sc.frame_current

    # Source poses: read from the F-curves when possible, else let Blender evaluate the frame.
    direct = direct_poses(S)
    src_names = {s for s, _, _, _ in M} | {"Hips"}

    def source_at(f):
        if direct is not None:
            return direct(f)
        sc.frame_set(f)
        return {s: S.pose.bones[s].matrix.copy() for s in src_names}

    # Facing: the video's camera decides which way the person faces, so the hips can face
    # far from the rig's forward. "Rig" turns the whole source motion (poses and travel)
    # around the vertical through the start hip position so the hips face the rest forward,
    # which C maps onto the target's forward.
    turn = Matrix.Identity(4)
    facing = cfg.get("facing", "SOURCE")
    if facing != "SOURCE":
        fwd0 = body_frame(S, SB, "LeftUpLeg", "RightUpLeg")[0].col[1]
        hip_inv = SB["Hips"].matrix_local.to_3x3().inverted()
        cx = cy = 0.0
        pivot = None
        for f in (frames[:1] if facing == "START" else frames):
            hm = source_at(f)["Hips"]
            if pivot is None:
                pivot = hm.translation.copy()
            fw = hm.to_3x3() @ hip_inv @ fwd0
            fw -= up_s * fw.dot(up_s)
            if fw.length > 1e-6:
                a = math.atan2(fwd0.cross(fw).dot(up_s), fwd0.dot(fw))
                cx, cy = cx + math.cos(a), cy + math.sin(a)
        yaw = math.atan2(cy, cx) if (cx or cy) else 0.0
        turn = (Matrix.Translation(pivot) @ Matrix.Rotation(-yaw, 4, up_s)
                @ Matrix.Translation(-pivot))

    # Finger limits: hand tracking sometimes bends a knuckle far past what a hand can do
    # (e.g. 135 deg); keep every finger joint inside a natural range.
    flim = finger_limiter(TB, prof) if cfg.get("finger_limits", True) else {}
    limited, limited_frames = 0, 0

    # ---------------- pass 1: FK retarget
    F = []
    for i, f in enumerate(frames):
        hit = False
        sp = source_at(f)
        spose = {s: turn @ sp[s] for s, _, _, _ in M}
        Mw, L = {}, {}
        hip_loc = Vector()
        for n in order:
            p = parent_of(n)
            base = (Mw[p] @ rest_rel[n]) if p else rest_rel[n].copy()
            if n in t2s:
                s = t2s[n]
                desired = C @ (spose[s].to_3x3() @ src_rest_inv[s]) @ Ci @ tgt_ref[n]
                if clav_lift.get(n):
                    # raise/lower in the plane of the clavicle and the chest's up axis
                    b3 = base.to_3x3()
                    u = (b3 @ tgt_rest3_inv[n] @ up_t).normalized()
                    d = desired @ clav_dir[n]
                    ax = d.cross(u)
                    if ax.length > 1e-6:
                        desired = Matrix.Rotation(clav_lift[n], 3, ax.normalized()) @ desired
                if n in flim:
                    desired, clamped = limit_finger(desired, n, flim, Mw)
                    if clamped:
                        limited += 1
                        hit = True
                q =(base.to_3x3().inverted() @ desired).to_quaternion().normalized()
                tl = Vector()
                if n == hip_t:
                    delta = C @ (spose[s].translation - src_hip0) * k
                    if cfg["root_motion"] == "IN_PLACE":
                        delta = up_t * delta.dot(up_t)
                    tl = base.inverted() @ (tgt_hip0 + delta)
                    hip_loc = tl.copy()
                Mw[n] = base @ Matrix.Translation(tl) @ q.to_matrix().to_4x4()
                L[n] = q
            else:
                Mw[n] = base @ U[n]
        limited_frames += hit
        F.append(dict(L=L, hip=hip_loc, Mw={n: Mw[n].copy() for n in keep_mw},
                      sh={n: spose[n].translation.dot(up_s) for n in foot_src}))
        if progress:
            progress((0.3 if rigify else 0.8) * (i + 1) / len(frames))

    stats = dict(rig=prof["label"], frames=f"{f0}-{f1}", bones=len(M), root_scale=round(k, 4))
    stats["source read"] = "F-curves" if direct is not None else "scene frames"
    if flim:
        stats["finger limits"] = f"{limited} joints on {limited_frames} frames"
    if facing != "SOURCE":
        stats["facing"] = f"turned {math.degrees(-yaw):+.1f} deg to the rig"
    if clav_lift:
        offs = ", ".join(f"{math.degrees(v):+.1f}" for v in clav_lift.values())
        stats["shoulders"] = f"{'match rest' if mode == 'REST' else 'match direction'} ({offs} deg)"
    if prof["skipped"]:
        stats["skipped"] = len(prof["skipped"])

    # ---------------- pass 2: foot contact / floor IK
    if cfg["foot_fix"] and legs:
        unreached, worst = 0, 0.0
        for s, th, ca, fo, to in legs:
            ra, rt = TB[fo].head_local.dot(up_t), TB[to].head_local.dot(up_t)
            sra, srt = SB[f"{s}Foot"].head_local.dot(up_s), SB[f"{s}ToeBase"].head_local.dot(up_s)
            raw, pens = [], []
            for fd in F:
                za, zt = fd["Mw"][fo].translation.dot(up_t), fd["Mw"][to].translation.dot(up_t)
                ea, et = fd["sh"][f"{s}Foot"] - sra, fd["sh"][f"{s}ToeBase"] - srt
                pen = max(0.0, ra - za, rt - zt)
                if ea <= et:
                    dc, e = ra + max(ea, 0.0) * k - za, ea
                else:
                    dc, e = rt + max(et, 0.0) * k - zt, et
                span = max(cfg["plant_off"] - cfg["plant_on"], 1e-6)
                w = min(max((cfg["plant_off"] - e) / span, 0.0), 1.0)
                raw.append(max(w * dc, pen))
                pens.append(pen)
            worst = max(worst, max(pens))              # target armature units
            d_all = [max(v, p) for v, p in zip(gaussian(raw, cfg["smooth"]), pens)]
            parent = parent_of(th)
            for fd, d in zip(F, d_all):
                if abs(d) < 1e-7 * k:
                    continue
                Mw = fd["Mw"]
                A, B, Cj = Mw[th].translation, Mw[ca].translation, Mw[fo].translation
                Cn = Cj + up_t * d
                l1, l2 = (B - A).length, (Cj - B).length
                v = Cn - A
                dist = v.length
                dc_ = min(max(dist, abs(l1 - l2) + 1e-5 * (l1 + l2)), (l1 + l2) * 0.9995)
                if abs(dc_ - dist) > 1e-7 * (l1 + l2):
                    unreached += 1
                u = v.normalized()
                Cn = A + u * dc_
                pole = (B - A) - u * (B - A).dot(u)
                if pole.length < 1e-6 * (l1 + l2):
                    pole = Mw[th].to_3x3() @ Vector((0.0, 0.0, 1.0))
                    pole -= u * pole.dot(u)
                pole.normalize()
                a = (l1 * l1 + dc_ * dc_ - l2 * l2) / (2 * dc_)
                Bn = A + u * a + pole * math.sqrt(max(l1 * l1 - a * a, 0.0))
                R1 = (B - A).rotation_difference(Bn - A).to_matrix()
                th_rot = R1 @ Mw[th].to_3x3()
                R2 = (R1 @ (Cj - B)).rotation_difference(Cn - Bn).to_matrix()
                ca_rot = R2 @ R1 @ Mw[ca].to_3x3()
                fo_rot = Mw[fo].to_3x3()
                base_th = (Mw[parent] @ rest_rel[th]).to_3x3()
                fd["L"][th] = (base_th.inverted() @ th_rot).to_quaternion().normalized()
                fd["L"][ca] = ((th_rot @ rest_rel[ca].to_3x3()).inverted() @ ca_rot).to_quaternion().normalized()
                fd["L"][fo] = ((ca_rot @ rest_rel[fo].to_3x3()).inverted() @ fo_rot).to_quaternion().normalized()
        stats["max sink fixed (cm)"] = round(worst * T.matrix_world.to_scale()[0] * 100, 1)
        if unreached:
            stats["ik_unreachable"] = unreached

    # ---------------- pass 3: twist bones
    series_extra = {}
    if cfg["twist"]:
        fr = {"UPPER": (cfg["upper_1"], cfg["upper_2"]), "LOWER": (cfg["lower_1"], cfg["lower_2"])}
        yax = Vector((0.0, 1.0, 0.0))
        for limb, child, tw1, tw2, kind in prof["twist"]:
            if not all(n in TB for n in (limb, tw1, tw2)) or limb not in t2s or (child and child not in t2s):
                continue
            n1, n2 = fr[kind]
            if child is None:
                ang = [twist_y(fd["L"][limb]) for fd in F]
            else:
                rr = rest_rel[child].to_quaternion()
                ang = [twist_y(rr @ fd["L"][child] @ rr.inverted()) for fd in F]
            ang = unwrap(ang)
            series_extra[tw1] = [Quaternion(yax, a * n1) for a in ang]
            series_extra[tw2] = [Quaternion(yax, a * (n2 - n1)) for a in ang]
        if series_extra:
            stats["twist_bones"] = len(series_extra)
    if progress:
        progress(0.9)

    # ---------------- write action
    name = cfg["action_name"].strip() or f"{T.name}_RGBMoCap_{S.name}"
    T.animation_data_create()
    prev = T.animation_data.action
    if prev:
        prev.use_fake_user = True
    old = bpy.data.actions.get(name)
    if old:
        old.name = name + "_old"
        old.use_fake_user = True
    act = bpy.data.actions.new(name)
    T.animation_data.action = act

    def write(path, idx, vals, group):
        fc = _fcurve(act, T, path, idx, group)
        fc.keyframe_points.add(len(vals))
        co = []
        for f, v in zip(frames, vals):
            co += [f, v]
        fc.keyframe_points.foreach_set("co", co)
        fc.keyframe_points.foreach_set("interpolation", [2] * len(vals))   # LINEAR
        fc.update()

    if rigify:
        # armature-space rotation of every solved bone (foot fix included) + hip position.
        # Unmapped bones in between are at rest here, so each mapped bone hangs from its
        # nearest mapped ancestor by their rest offset.
        solved = [n for n in order if n in t2s]
        rest3 = {n: TB[n].matrix_local.to_3x3() for n in solved}
        mp = {n: mapped_parent(n) for n in solved}
        mats = []
        for fd in F:
            W = {}
            for n in solved:
                p = mp[n]
                base = (W[p] @ rest3[p].inverted() @ rest3[n]) if p else rest3[n]
                W[n] = base @ fd["L"][n].to_matrix()
            mats.append((W, rest_rel[hip_t] @ fd["hip"]))
        stats.update(bake_controls(T, prof, mats, write, cfg,
                                 progress=(lambda x: progress(0.3 + 0.7 * x)) if progress else None))
        _reassign_action(T, act)
        if cfg["set_scene_range"]:
            sc.frame_start, sc.frame_end = f0, f1
        sc.frame_set(frame_before)
        stats["action"] = act.name
        if prev:
            stats["kept_previous"] = prev.name
        return stats

    series = {n: [fd["L"][n] for fd in F] for _, n, _, _ in M}
    series.update(series_extra)
    for qs in series.values():
        for i in range(1, len(qs)):
            if qs[i].dot(qs[i - 1]) < 0:
                qs[i] = -qs[i]

    for n, qs in series.items():
        T.pose.bones[n].rotation_mode = "QUATERNION"
        for i in range(4):
            write(f'pose.bones["{n}"].rotation_quaternion', i, [q[i] for q in qs], n)
    for i in range(3):
        write(f'pose.bones["{hip_t}"].location', i, [fd["hip"][i] for fd in F], hip_t)
    for n, mb in U.items():
        if n not in series:
            T.pose.bones[n].matrix_basis = mb
    _reassign_action(T, act)

    if cfg["set_scene_range"]:
        sc.frame_start, sc.frame_end = f0, f1
    sc.frame_set(frame_before)
    stats["action"] = act.name
    if prev:
        stats["kept_previous"] = prev.name
    if progress:
        progress(1.0)
    return stats


# =====================================================================  UI
def _is_armature(self, obj):
    return obj.type == "ARMATURE"


def _is_target(self, obj):
    return obj.type == "ARMATURE" and obj != self.source


class RGBRT_Props(PropertyGroup):
    source: PointerProperty(name="Source", type=bpy.types.Object, poll=_is_armature,
                            description="Armature baked by the RGB MoCap Bone Stream add-on")
    target: PointerProperty(name="Target", type=bpy.types.Object, poll=_is_target,
                            description="CC3/CC4, Mixamo, Mixamo Rig or Rigify armature to receive the motion")
    target_type: EnumProperty(name="Rig Type", default="AUTO", items=(
        ("AUTO", "Auto", "Detect from bone names"),
        ("CC3", "Bone CC3", "Reallusion Character Creator 3/4 rig (CC_Base_ bones)"),
        ("MIXAMO", "Bone Mixamo", "Mixamo rig (mixamorig: bones)"),
        ("MIXAMO_RIG", "RIG Mixamo", "Control rig made by the Mixamo Rig add-on: keys the FK controls (Ctrl_*)"),
        ("RIGIFY", "RIG CC3 Rigify", "Generated Rigify rig: keys the torso, spine, limb (FK or IK) and "
                                      "finger controls")))
    limb_mode: EnumProperty(name="Limbs", default="FK", items=(
        ("FK", "FK", "Key the FK controls of the arms and legs and switch the limbs to FK"),
        ("IK", "IK", "Key the hand, foot, elbow and knee IK controls and switch the limbs to IK. "
                     "The FK controls are keyed too, so the rig's IK-FK sliders still work")))
    ik_pole: BoolProperty(name="Pole Targets", default=True,
                          description="Aim elbows and knees with the pole target controls. Off: with "
                                      "the roll of the upper arm and thigh IK controls")
    ik_stretch: BoolProperty(name="IK Stretch", default=False,
                             description="Let arms and legs stretch when a hand or foot is pulled out of "
                                         "reach. Rigify's stretch also shortens bent limbs a little, so "
                                         "elbows and knees end up a few centimetres off the captured pose")
    action_name: StringProperty(name="Action", default="",
                                description="Name of the new action. Empty: <target>_RGBMoCap_<source>")
    root_motion: EnumProperty(name="Root Motion", default="FULL", items=(
        ("FULL", "Full", "Keep travel and height of the hips"),
        ("IN_PLACE", "In Place", "Keep hip height only; remove horizontal travel")))
    facing: EnumProperty(name="Facing", default="START", items=(
        ("SOURCE", "Source", "Keep the heading the person had in the video (relative to the rig)"),
        ("START", "Rig (Start)", "Turn the whole motion around the vertical so the hips face the "
                                 "rig's forward direction at the first frame"),
        ("AVERAGE", "Rig (Average)", "Turn the whole motion so the hips face the rig's forward "
                                     "direction on average over the frame range")))
    use_source_range: BoolProperty(name="Use Source Frame Range", default=True)
    frame_start: IntProperty(name="Start", default=1)
    frame_end: IntProperty(name="End", default=250)
    foot_fix: BoolProperty(name="Foot Contact Fix", default=True,
                           description="Leg IK: keep planted feet on the floor and stop feet going below it")
    plant_on: FloatProperty(name="Planted Below", default=0.015, min=0.0, soft_max=0.2, precision=3,
                            subtype="DISTANCE", unit="LENGTH",
                            description="Source foot height above rest treated as fully planted")
    plant_off: FloatProperty(name="Free Above", default=0.05, min=0.0, soft_max=0.3, precision=3,
                             subtype="DISTANCE", unit="LENGTH",
                             description="Source foot height above rest treated as free (blend in between)")
    smooth: FloatProperty(name="Smoothing (frames)", default=1.5, min=0.0, max=10.0,
                          description="Gaussian smoothing of the foot height correction")
    twist: BoolProperty(name="Drive Twist Bones", default=True,
                        description="Spread limb roll over the CC twist bones")
    upper_1: FloatProperty(name="Upper Twist01", default=-0.6, min=-1.5, max=1.5,
                           description="Upper arm / thigh: share of roll on Twist01 (shoulder / hip end)")
    upper_2: FloatProperty(name="Upper Twist02", default=-0.25, min=-1.5, max=1.5,
                           description="Upper arm / thigh: share of roll on Twist02 (middle)")
    lower_1: FloatProperty(name="Lower Twist01", default=0.25, min=-1.5, max=1.5,
                           description="Forearm / calf: share of hand / foot roll on Twist01 (elbow / knee end)")
    lower_2: FloatProperty(name="Lower Twist02", default=0.75, min=-1.5, max=1.5,
                           description="Forearm / calf: share of hand / foot roll on Twist02 (middle)")
    shoulder_mode: EnumProperty(name="Shoulders", default="AUTO", items=(
        ("AUTO", "Auto", "Mixamo, Mixamo Rig, Rigify: Match Rest. CC3: Match Direction"),
        ("REST", "Match Rest", "Keep the target's rest shoulder height and add only the source "
                               "collar's movement (fixes shrugging on Mixamo rigs)"),
        ("DIRECTION", "Match Direction", "Copy the source collar's direction as is")))
    spine_mode: EnumProperty(name="Spine", default="REST", items=(
        ("REST", "Match Rest", "Keep the target's rest spine curve and add the source bending "
                               "(avoids a kinked back from the different joint spacing)"),
        ("DIRECTION", "Match Direction", "Copy each source spine segment's direction as is")))
    leg_mode: EnumProperty(name="Legs", default="REST", items=(
        ("REST", "Match Rest", "Keep the target's straight rest legs and add the source leg "
                               "movement (avoids bowed legs: the source knees sit wider than "
                               "its hips and ankles)"),
        ("DIRECTION", "Match Direction", "Copy each source thigh and shin direction as is")))
    finger_limits: BoolProperty(name="Finger Limits", default=True,
                                description="Keep finger joints inside natural ranges when the hand "
                                            "tracking bends them too far (knuckle 90, middle 110, tip 80 "
                                            "deg); the extra curl moves to the next joint")
    foot_mode: EnumProperty(name="Feet", default="REST", items=(
        ("REST", "Match Rest", "Keep the target's rest foot and toe pitch and add the source "
                               "movement (keeps feet flat when the rest feet are angled differently)"),
        ("DIRECTION", "Match Direction", "Copy the source foot's direction as is")))
    shoulder_lift: FloatProperty(name="Extra Lift", default=0.0, subtype="ANGLE",
                                 soft_min=math.radians(-30), soft_max=math.radians(30),
                                 description="Raise (+) or lower (-) both shoulders on top of the mode")
    reset_other: BoolProperty(name="Reset Other Bones to Rest", default=True,
                              description="Put bones this tool does not key (face, share, end bones) at rest")
    set_scene_range: BoolProperty(name="Set Scene Frame Range", default=True)
    last_report: StringProperty(default="")


def _resolved_kind(p):
    return detect_kind(p.target) if p.target_type == "AUTO" else p.target_type


class RGBRT_OT_pick(Operator):
    bl_idname = "rgbrt.pick"
    bl_label = "Use Selected"
    bl_description = "Use the active (selected) armature"
    bl_options = {"REGISTER", "UNDO"}
    role: EnumProperty(items=(("SOURCE", "Source", ""), ("TARGET", "Target", "")))

    def execute(self, context):
        p = context.scene.rgbmocap_retarget
        obj = context.active_object
        if obj is None or obj.type != "ARMATURE":
            self.report({"ERROR"}, "Select an armature first (click it in the viewport or Outliner).")
            return {"CANCELLED"}
        if self.role == "SOURCE":
            ok, msg = source_status(obj)
            if not ok:
                self.report({"ERROR"}, f"{obj.name}: {msg}")
                return {"CANCELLED"}
            if p.target == obj:
                p.target = None
            p.source = obj
        else:
            if obj == p.source:
                self.report({"ERROR"}, "Target must be a different armature from the source.")
                return {"CANCELLED"}
            p.target = obj
        return {"FINISHED"}


class RGBRT_OT_match_facing(Operator):
    bl_idname = "rgbrt.match_facing"
    bl_label = "Match Source Facing"
    bl_description = "Rotate the target object around world Z so it faces the same way as the source"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        p = context.scene.rgbmocap_retarget
        return p.source and p.target and _resolved_kind(p)

    def execute(self, context):
        p = context.scene.rgbmocap_retarget
        S, T = p.source, p.target
        prof = get_profile(T, p.target_type)
        C, _, _ = axis_conversion(S, T, prof)
        Fs, _ = body_frame(S, S.data.bones, "LeftUpLeg", "RightUpLeg")
        fwd_s = S.matrix_world.to_3x3() @ Fs.col[1]
        fwd_t = T.matrix_world.to_3x3() @ (C @ Fs.col[1])
        a = math.atan2(fwd_s.y, fwd_s.x) - math.atan2(fwd_t.y, fwd_t.x)
        a = math.atan2(math.sin(a), math.cos(a))          # shortest turn
        loc = T.matrix_world.translation.copy()
        T.matrix_world = (Matrix.Translation(loc) @ Matrix.Rotation(a, 4, "Z")
                          @ Matrix.Translation(-loc) @ T.matrix_world)
        self.report({"INFO"}, f"Rotated {T.name} by {math.degrees(a):.1f} degrees")
        return {"FINISHED"}


class RGBRT_OT_retarget(Operator):
    bl_idname = "rgbrt.retarget"
    bl_label = "Retarget"
    bl_description = "Bake the source motion onto the target as a new action"
    bl_options = {"REGISTER", "UNDO"}

    @classmethod
    def poll(cls, context):
        p = context.scene.rgbmocap_retarget
        return p.target is not None and source_status(p.source)[0] and _resolved_kind(p) is not None

    def execute(self, context):
        p = context.scene.rgbmocap_retarget
        if context.mode != "OBJECT":
            bpy.ops.object.mode_set(mode="OBJECT")
        cfg = {k: getattr(p, k) for k in (
            "action_name", "root_motion", "facing", "use_source_range", "frame_start", "frame_end",
            "foot_fix", "plant_on", "plant_off", "smooth", "twist", "upper_1", "upper_2",
            "lower_1", "lower_2", "spine_mode", "leg_mode", "foot_mode", "finger_limits", "shoulder_mode", "shoulder_lift", "reset_other",
            "limb_mode", "ik_pole", "ik_stretch",
            "set_scene_range")}
        wm = context.window_manager
        wm.progress_begin(0, 100)
        try:
            prof = get_profile(p.target, p.target_type)
            if prof["kind"] != "CC3":
                cfg["twist"] = False
            stats = retarget(p.source, p.target, prof, cfg,
                             progress=lambda x: wm.progress_update(int(x * 100)))
        except Exception as exc:          # report to the user instead of a traceback popup
            self.report({"ERROR"}, f"Retarget failed: {exc}")
            return {"CANCELLED"}
        finally:
            wm.progress_end()
        p.last_report = " | ".join(f"{k}: {v}" for k, v in stats.items())
        self.report({"INFO"}, f"Retargeted to {stats['action']} ({stats['frames']})")
        return {"FINISHED"}


class RGBRT_PT_main(Panel):
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "RGB MoCap"
    bl_label = "Retarget"
    bl_order = 1

    def draw(self, context):
        p = context.scene.rgbmocap_retarget
        box = self.layout.box()
        col = box.column(align=True)

        def line(label):
            split = col.split(factor=0.3, align=True)
            split.label(text=label)
            return split.row(align=True)

        # --- status of source and target (one line, shown under the fields)
        src_ok, src_msg = source_status(p.source)
        tgt_ok, tgt_msg, prof = False, "Pick the CC3, Mixamo, Mixamo Rig or Rigify armature", None
        if p.target:
            if _resolved_kind(p) is None:
                tgt_msg = "Rig not recognised: choose Bone CC3, Bone Mixamo, RIG Mixamo or RIG CC3 Rigify"
            else:
                try:
                    prof = get_profile(p.target, p.target_type)
                    tgt_ok = True
                    tgt_msg = f"{len(prof['map'])} bones"
                    if prof["skipped"]:
                        tgt_msg += f", {len(prof['skipped'])} missing"
                except RuntimeError as exc:
                    tgt_msg = str(exc)

        # 1. source
        row = line("Source")
        row.alert = p.source is not None and not src_ok
        row.prop(p, "source", text="")
        row.operator("rgbrt.pick", text="", icon="EYEDROPPER").role = "SOURCE"
        # 2. target + rig type
        row = line("Target")
        row.alert = p.target is not None and not tgt_ok
        row.prop(p, "target", text="")
        row.operator("rgbrt.pick", text="", icon="EYEDROPPER").role = "TARGET"
        line("Rig").prop(p, "target_type", text="")

        if not src_ok:
            col.label(text=src_msg, icon="ERROR" if p.source else "INFO")
        elif not tgt_ok:
            col.label(text=tgt_msg, icon="ERROR" if p.target else "INFO")
        else:
            rng = src_msg.rsplit("(", 1)[-1].rstrip(")").strip()
            kind = {"CC3": "Bone CC3", "MIXAMO": "Bone Mixamo", "MIXAMO_RIG": "RIG Mixamo",
                    "RIGIFY": "RIG CC3 Rigify"}[prof["kind"]]
            sub = col.row()
            sub.enabled = False
            sub.label(text=f"{kind} · {tgt_msg} · frames {rng}")

        # 3. retarget settings
        col.separator()
        row = line("Action")
        row.prop(p, "action_name", text="", placeholder="auto")
        if prof and prof["kind"] == "RIGIFY":
            row = line("Limbs")
            row.prop(p, "limb_mode", expand=True)
            if p.limb_mode == "IK":
                row = line("")
                row.prop(p, "ik_pole", toggle=True)
                row.prop(p, "ik_stretch", toggle=True)
        row = line("Root")
        row.prop(p, "root_motion", text="")
        row = line("Facing")
        row.prop(p, "facing", text="")
        row = line("Frames")
        row.prop(p, "use_source_range", text="Source Range" if p.use_source_range else "",
                 icon="TIME", toggle=True)
        if not p.use_source_range:
            row.prop(p, "frame_start", text="")
            row.prop(p, "frame_end", text="")

        col.separator()
        big = col.row(align=True)
        big.scale_y = 1.5
        big.operator("rgbrt.match_facing", text="", icon="ORIENTATION_GIMBAL")
        big.operator("rgbrt.retarget", icon="PLAY")


class RGBRT_PT_feet(Panel):
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "RGB MoCap"
    bl_parent_id = "RGBRT_PT_main"
    bl_label = "Foot Contact"
    bl_options = {"DEFAULT_CLOSED"}

    def draw_header(self, context):
        self.layout.prop(context.scene.rgbmocap_retarget, "foot_fix", text="")

    def draw(self, context):
        p = context.scene.rgbmocap_retarget
        col = self.layout.column()
        col.active = p.foot_fix
        col.prop(p, "plant_on")
        col.prop(p, "plant_off")
        col.prop(p, "smooth")


class RGBRT_PT_twist(Panel):
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "RGB MoCap"
    bl_parent_id = "RGBRT_PT_main"
    bl_label = "Twist Bones (CC3)"
    bl_options = {"DEFAULT_CLOSED"}

    @classmethod
    def poll(cls, context):
        return _resolved_kind(context.scene.rgbmocap_retarget) == "CC3"

    def draw_header(self, context):
        self.layout.prop(context.scene.rgbmocap_retarget, "twist", text="")

    def draw(self, context):
        p = context.scene.rgbmocap_retarget
        col = self.layout.column()
        col.active = p.twist
        col.label(text="Upper arm / thigh (counter-roll):")
        row = col.row(align=True)
        row.prop(p, "upper_1", text="01")
        row.prop(p, "upper_2", text="02")
        col.label(text="Forearm / calf (follow hand / foot):")
        row = col.row(align=True)
        row.prop(p, "lower_1", text="01")
        row.prop(p, "lower_2", text="02")


class RGBRT_PT_shoulders(Panel):
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "RGB MoCap"
    bl_parent_id = "RGBRT_PT_main"
    bl_label = "Body Parts"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        p = context.scene.rgbmocap_retarget
        col = self.layout.column()
        col.prop(p, "spine_mode", text="Spine")
        col.separator()
        col.prop(p, "shoulder_mode", text="Shoulders")
        col.prop(p, "shoulder_lift")
        col.separator()
        col.prop(p, "leg_mode", text="Legs")
        col.prop(p, "foot_mode", text="Feet")
        col.separator()
        col.prop(p, "finger_limits")


class RGBRT_PT_options(Panel):
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "RGB MoCap"
    bl_parent_id = "RGBRT_PT_main"
    bl_label = "Options"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        p = context.scene.rgbmocap_retarget
        self.layout.prop(p, "reset_other")
        self.layout.prop(p, "set_scene_range")


class RGBRT_PT_result(Panel):
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "RGB MoCap"
    bl_parent_id = "RGBRT_PT_main"
    bl_label = "Last Result"

    @classmethod
    def poll(cls, context):
        return bool(context.scene.rgbmocap_retarget.last_report)

    def draw(self, context):
        col = self.layout.column(align=True)
        for line in context.scene.rgbmocap_retarget.last_report.split(" | "):
            col.label(text=line)


CLASSES = (RGBMOCAP_Preferences, RGBMOCAP_OT_GetApp, RGBMOCAP_OT_InstallApp, RGBMOCAP_OT_BoneStreamConnect, RGBMOCAP_OT_BoneStreamDisconnect,
           RGBMOCAP_OT_BoneStreamClean, RGBMOCAP_OT_BoneStreamBake, RGBMOCAP_PT_BoneStream,
           RGBMOCAP_FaceProps, RGBMOCAP_OT_FaceLink, RGBMOCAP_OT_FaceUnlink, RGBMOCAP_OT_FaceBake,
           RGBMOCAP_PT_BoneStreamFace)

RETARGET_CLASSES = (RGBRT_Props, RGBRT_OT_pick, RGBRT_OT_match_facing, RGBRT_OT_retarget,
                    RGBRT_PT_main, RGBRT_PT_feet, RGBRT_PT_twist, RGBRT_PT_shoulders, RGBRT_PT_options,
                    RGBRT_PT_result)


def register():
    for cls in CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.WindowManager.rgbmocap_bone_stream_port = bpy.props.IntProperty(
        name='Port', default=PORT, min=1024, max=65535, options={'SKIP_SAVE'})
    bpy.types.WindowManager.rgbmocap_bone_stream_port_lock = BoolProperty(
        name='Lock Port', default=True, options={'SKIP_SAVE'},
        description='Keep the port from being changed. Turn off to enter another port')
    bpy.app.handlers.load_pre.append(before_load)
    bpy.app.handlers.undo_post.append(after_undo)
    bpy.app.handlers.redo_post.append(after_undo)
    bpy.types.Scene.rgbmocap_face = PointerProperty(type=RGBMOCAP_FaceProps)
    for cls in RETARGET_CLASSES:
        bpy.utils.register_class(cls)
    bpy.types.Scene.rgbmocap_retarget = PointerProperty(type=RGBRT_Props)


def unregister():
    if hasattr(bpy.types.Scene, 'rgbmocap_retarget'):
        del bpy.types.Scene.rgbmocap_retarget
    for cls in reversed(RETARGET_CLASSES):
        bpy.utils.unregister_class(cls)
    before_load(None)
    bpy.app.handlers.load_pre.remove(before_load)
    bpy.app.handlers.undo_post.remove(after_undo)
    bpy.app.handlers.redo_post.remove(after_undo)
    del bpy.types.WindowManager.rgbmocap_bone_stream_port_lock
    del bpy.types.WindowManager.rgbmocap_bone_stream_port
    if hasattr(bpy.types.Scene, 'rgbmocap_face'):
        del bpy.types.Scene.rgbmocap_face
    for cls in reversed(CLASSES):
        bpy.utils.unregister_class(cls)
