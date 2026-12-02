"""RGB MoCap Retarget - Blender add-on.

Retargets the armature baked by the RGB MoCap Bone Stream add-on ("Person N",
Mixamo-style bone names, T-pose rest) onto a Reallusion CC3/CC4 rig or a Mixamo rig.

Install: Edit > Preferences > Add-ons > (v) menu > Install from Disk... > pick this .py,
then enable "RGB MoCap Retarget". Or open it in the Text Editor and Run Script
(registers it for the current session only).

Panel: 3D Viewport > Sidebar (N) > "RGB Retarget".
"""

bl_info = {
    "name": "RGB MoCap Retarget",
    "author": "RGB MoCap user tools",
    "version": (1, 0, 0),
    "blender": (4, 2, 0),
    "location": "View3D > Sidebar > RGB Retarget",
    "description": "Retarget RGB MoCap baked stream armatures to Reallusion CC3/CC4 or Mixamo rigs",
    "category": "Animation",
}

import math

import bpy
from bpy.props import (BoolProperty, EnumProperty, FloatProperty, IntProperty,
                       PointerProperty, StringProperty)
from bpy.types import Operator, Panel, PropertyGroup
from mathutils import Matrix, Quaternion, Vector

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


def detect_kind(obj):
    if obj is None or obj.type != "ARMATURE":
        return None
    TB = obj.data.bones
    if "CC_Base_Hip" in TB:
        return "CC3"
    if mixamo_prefix(TB) is not None:
        return "MIXAMO"
    return None


def get_profile(obj, kind):
    kind = detect_kind(obj) if kind == "AUTO" else kind
    if kind == "CC3":
        return cc3_profile(obj.data.bones)
    if kind == "MIXAMO":
        return mixamo_profile(obj.data.bones)
    raise RuntimeError("Could not recognise the target rig. Choose CC3 or Mixamo explicitly.")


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
def retarget(S, T, prof, cfg, progress=None):
    SB, TB = S.data.bones, T.data.bones
    M = prof["map"]
    missing = [x[0] for x in M if x[0] not in SB]
    if missing:
        raise RuntimeError(f"Source bones missing: {missing}")
    t2s = {t: s for s, t, _, _ in M}
    C, up_s, up_t = axis_conversion(S, T, prof)
    Ci = C.transposed()

    def mapped_parent(name):
        p = TB[name].parent
        while p and p.name not in t2s:
            p = p.parent
        return p.name if p else None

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
        mode = "REST" if prof["kind"] == "MIXAMO" else "DIRECTION"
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

    order = []

    def walk(b):
        order.append(b)
        for c in b.children:
            walk(c)
    for b in TB:
        if b.parent is None:
            walk(b)
    rest_rel = {b.name: (b.parent.matrix_local.inverted() @ b.matrix_local) if b.parent
                else b.matrix_local.copy() for b in TB}

    twist_bones = {n for spec in prof["twist"] for n in spec[2:4]} if cfg["twist"] else set()
    keyed = set(t2s) | twist_bones
    # Pose of bones this tool does not key (rest, or the current pose if kept).
    U = {pb.name: (Matrix.Identity(4) if cfg["reset_other"] else pb.matrix_basis.copy())
         for pb in T.pose.bones if pb.name not in keyed}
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
        keep_mw |= {th, ca, fo, to, TB[th].parent.name}
    foot_src = [n for s, *_ in legs for n in (f"{s}Foot", f"{s}ToeBase")]
    frame_before = sc.frame_current

    # ---------------- pass 1: FK retarget
    F = []
    for i, f in enumerate(frames):
        sc.frame_set(f)
        spose = {s: S.pose.bones[s].matrix.copy() for s, _, _, _ in M}
        Mw, L = {}, {}
        hip_loc = Vector()
        for b in order:
            n = b.name
            base = (Mw[b.parent.name] @ rest_rel[n]) if b.parent else rest_rel[n].copy()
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
        F.append(dict(L=L, hip=hip_loc, Mw={n: Mw[n].copy() for n in keep_mw},
                      sh={n: spose[n].translation.dot(up_s) for n in foot_src}))
        if progress:
            progress(0.8 * (i + 1) / len(frames))

    stats = dict(rig=prof["label"], frames=f"{f0}-{f1}", bones=len(M), root_scale=round(k, 4))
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
            parent = TB[th].parent.name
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
    series = {n: [fd["L"][n] for fd in F] for _, n, _, _ in M}
    series.update(series_extra)
    for qs in series.values():
        for i in range(1, len(qs)):
            if qs[i].dot(qs[i - 1]) < 0:
                qs[i] = -qs[i]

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

    for n, qs in series.items():
        T.pose.bones[n].rotation_mode = "QUATERNION"
        for i in range(4):
            write(f'pose.bones["{n}"].rotation_quaternion', i, [q[i] for q in qs], n)
    for i in range(3):
        write(f'pose.bones["{hip_t}"].location', i, [fd["hip"][i] for fd in F], hip_t)
    for n, mb in U.items():
        if n not in series:
            T.pose.bones[n].matrix_basis = mb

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
                            description="CC3/CC4 or Mixamo armature to receive the motion")
    target_type: EnumProperty(name="Rig Type", default="AUTO", items=(
        ("AUTO", "Auto", "Detect from bone names"),
        ("CC3", "CC3", "Reallusion Character Creator 3/4 rig (CC_Base_ bones)"),
        ("MIXAMO", "Mixamo", "Mixamo rig (mixamorig: bones)")))
    action_name: StringProperty(name="Action", default="",
                                description="Name of the new action. Empty: <target>_RGBMoCap_<source>")
    root_motion: EnumProperty(name="Root Motion", default="FULL", items=(
        ("FULL", "Full", "Keep travel and height of the hips"),
        ("IN_PLACE", "In Place", "Keep hip height only; remove horizontal travel")))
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
        ("AUTO", "Auto", "Mixamo: Match Rest. CC3: Match Direction"),
        ("REST", "Match Rest", "Keep the target's rest shoulder height and add only the source "
                               "collar's movement (fixes shrugging on Mixamo rigs)"),
        ("DIRECTION", "Match Direction", "Copy the source collar's direction as is")))
    spine_mode: EnumProperty(name="Spine", default="REST", items=(
        ("REST", "Match Rest", "Keep the target's rest spine curve and add the source bending "
                               "(avoids a kinked back from the different joint spacing)"),
        ("DIRECTION", "Match Direction", "Copy each source spine segment's direction as is")))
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
            "action_name", "root_motion", "use_source_range", "frame_start", "frame_end",
            "foot_fix", "plant_on", "plant_off", "smooth", "twist", "upper_1", "upper_2",
            "lower_1", "lower_2", "spine_mode", "foot_mode", "shoulder_mode", "shoulder_lift", "reset_other",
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
    bl_category = "RGB Retarget"
    bl_label = "RGB MoCap Retarget"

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
        tgt_ok, tgt_msg, prof = False, "Pick the CC3 or Mixamo armature", None
        if p.target:
            if _resolved_kind(p) is None:
                tgt_msg = "Rig not recognised: choose CC3 or Mixamo"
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
            kind = "CC3" if prof["kind"] == "CC3" else "Mixamo"
            sub = col.row()
            sub.enabled = False
            sub.label(text=f"{kind} · {tgt_msg} · frames {rng}")

        # 3. retarget settings
        col.separator()
        row = line("Action")
        row.prop(p, "action_name", text="", placeholder="auto")
        row = line("Root")
        row.prop(p, "root_motion", text="")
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
    bl_category = "RGB Retarget"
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
    bl_category = "RGB Retarget"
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
    bl_category = "RGB Retarget"
    bl_parent_id = "RGBRT_PT_main"
    bl_label = "Spine, Shoulders & Feet"
    bl_options = {"DEFAULT_CLOSED"}

    def draw(self, context):
        p = context.scene.rgbmocap_retarget
        col = self.layout.column()
        col.prop(p, "spine_mode", text="Spine")
        col.separator()
        col.prop(p, "shoulder_mode", text="Shoulders")
        col.prop(p, "shoulder_lift")
        col.separator()
        col.prop(p, "foot_mode", text="Feet")


class RGBRT_PT_options(Panel):
    bl_space_type = "VIEW_3D"
    bl_region_type = "UI"
    bl_category = "RGB Retarget"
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
    bl_category = "RGB Retarget"
    bl_parent_id = "RGBRT_PT_main"
    bl_label = "Last Result"

    @classmethod
    def poll(cls, context):
        return bool(context.scene.rgbmocap_retarget.last_report)

    def draw(self, context):
        col = self.layout.column(align=True)
        for line in context.scene.rgbmocap_retarget.last_report.split(" | "):
            col.label(text=line)


classes = (RGBRT_Props, RGBRT_OT_pick, RGBRT_OT_match_facing, RGBRT_OT_retarget,
           RGBRT_PT_main, RGBRT_PT_feet, RGBRT_PT_twist, RGBRT_PT_shoulders, RGBRT_PT_options,
           RGBRT_PT_result)


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.Scene.rgbmocap_retarget = PointerProperty(type=RGBRT_Props)


def unregister():
    if hasattr(bpy.types.Scene, "rgbmocap_retarget"):
        del bpy.types.Scene.rgbmocap_retarget
    for c in reversed(classes):
        registered = getattr(bpy.types, c.__name__, None)
        if registered is not None:
            bpy.utils.unregister_class(registered)


if __name__ == "__main__":       # Text Editor > Run Script: (re)register for this session
    unregister()
    register()
