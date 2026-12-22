# SPDX-License-Identifier: GPL-3.0-or-later
"""Ce qui est partagé, et comment : lit les changements de la scène, applique ceux de l'autre côté.

Tout se passe dans le fil principal de Blender. Aucune référence à une donnée de Blender n'est gardée
entre deux appels (une annulation ou un fichier ouvert les invaliderait) : seuls les noms le sont.
"""

import array
import hashlib
import json
import os
import tempfile

import bmesh
import bpy
import numpy as np
from bpy.types import ID

# Ordre d'envoi : ce dont les autres dépendent d'abord.
TREES = ("textures", "node_groups", "materials", "worlds", "lights", "cameras", "speakers", "lightprobes")
BLOBS = ("armatures", "curves", "hair_curves", "pointclouds", "lattices", "metaballs", "grease_pencils",
         "volumes", "actions")
KINDS = TREES + BLOBS + ("meshes", "objects")
RANK = {kind: i for i, kind in enumerate(KINDS)}
TYPES = {k: getattr(bpy.types, getattr(bpy.types.BlendData.bl_rna.properties[k].fixed_type, "identifier"))
         for k in KINDS + ("collections", "images", "scenes", "sounds", "fonts") if hasattr(bpy.data, k)}
KINDS = tuple(k for k in KINDS if k in TYPES)

SKIP = {
    "rna_type", "name", "name_full", "original", "users", "is_evaluated", "session_uid", "preview", "tag",
    "use_fake_user", "is_library_indirect", "library", "library_weak_reference", "asset_data",
    "override_library", "select", "show_expanded", "is_active", "use_pin_to_last", "execution_time",
    "persistent_uid", "is_runtime_data", "is_missing", "is_embedded_data", "id_type", "animation_data",
    "active_material", "active_material_index", "node_tree", "is_override_data", "node_warnings", "bakes",
}
NODE_SKIP = {
    "inputs", "outputs", "internal_links", "parent", "location_absolute", "show_options", "show_preview",
    "show_texture", "width", "height", "dimensions", "warning_propagation", "bl_idname", "type",
    "bl_label", "bl_description", "bl_icon", "bl_static_type", "bl_width_default", "bl_width_min",
    "bl_width_max", "bl_height_default", "bl_height_min", "bl_height_max",
}
OBJECT_SKIP = {
    "mode", "data", "parent", "parent_type", "parent_bone", "matrix_parent_inverse", "matrix_world",
    "matrix_local", "matrix_basis", "location", "rotation_euler", "rotation_quaternion",
    "rotation_axis_angle", "rotation_mode", "scale", "dimensions", "bound_box", "active_shape_key",
    "active_shape_key_index", "pose", "type", "field", "collision", "soft_body", "rigid_body",
    "rigid_body_constraint", "motion_path", "animation_visualization", "active_selection_set",
    "is_from_instancer", "is_from_set", "is_instancer", "use_dynamic_topology_sculpting",
}
# Attribut de maillage : champ, type numpy, nombre de composantes.
ATTRS = {
    "FLOAT": ("value", np.float32, 1), "INT": ("value", np.int32, 1), "BOOLEAN": ("value", np.bool_, 1),
    "FLOAT_VECTOR": ("vector", np.float32, 3), "FLOAT2": ("vector", np.float32, 2),
    "FLOAT_COLOR": ("color", np.float32, 4), "BYTE_COLOR": ("color_srgb", np.float32, 4),
    "INT8": ("value", np.int8, 1), "INT16_2D": ("value", np.int16, 2), "INT32_2D": ("value", np.int32, 2),
    "QUATERNION": ("value", np.float32, 4), "FLOAT4X4": ("value", np.float32, 16),
}


def kind_of(id_):
    for kind, cls in TYPES.items():
        if isinstance(id_, cls):
            return kind
    return None


def get(kind, name):
    if kind not in TYPES:
        return None
    return getattr(bpy.data, kind).get(name)


def local(kind):
    """Les données de ce fichier : ni liées depuis une bibliothèque, ni inutilisées (un .blend ne les garde pas)."""
    return (x for x in getattr(bpy.data, kind) if x.library is None and x.users)


def digest(*parts):
    h = hashlib.blake2b(digest_size=16)
    for p in parts:
        h.update(p if isinstance(p, (bytes, bytearray, memoryview, np.ndarray)) else json.dumps(p).encode())
    return h.hexdigest()


# -----------------------------------------------------------------------------
# Réglages : un `bpy_struct` <-> un dictionnaire JSON.

def dump(s, skip=frozenset(), depth=0):
    out = {}
    for p in s.bl_rna.properties:
        i = p.identifier
        if i in SKIP or i in skip or p.type == 'COLLECTION':
            continue
        try:
            v = getattr(s, i)
        except (AttributeError, RuntimeError, ValueError, UnicodeDecodeError):
            continue
        if p.type == 'POINTER':
            if v is None:
                if not p.is_readonly:
                    out[i] = None
            elif isinstance(v, ID):
                if not p.is_readonly and not v.is_embedded_data and (k := kind_of(v)):
                    out[i] = {"$id": [k, v.name]}
            elif isinstance(v, bpy.types.ColorRamp):
                out[i] = {**dump(v), "$ramp": [[e.position, *e.color] for e in v.elements]}
            elif isinstance(v, bpy.types.CurveMapping):
                out[i] = {**dump(v), "$curves": [[[*pt.location, pt.handle_type] for pt in c.points]
                                                 for c in v.curves]}
            elif depth < 5 and (d := dump(v, skip, depth + 1)):
                out[i] = d
        elif p.is_readonly:
            continue
        elif p.type == 'ENUM' and p.is_enum_flag:
            out[i] = {"$set": sorted(v)}
        elif getattr(p, "is_array", False):
            out[i] = [x if isinstance(x, (bool, int, float)) else list(x) for x in v]
        elif isinstance(v, (bool, int, float, str)):
            out[i] = v
    return out


def load(s, data):
    """Écrit seulement ce qui diffère : chaque écriture coûte une mise à jour."""
    late = []
    for i, v in data.items():
        if not _load_one(s, i, v):
            late.append(i)
    for i in late:  # Un réglage peut n'être permis qu'après un autre.
        _load_one(s, i, data[i])


def _load_one(s, i, v):
    if i.startswith("$"):
        return True
    p = s.bl_rna.properties.get(i)
    if p is None:
        return True
    try:
        if isinstance(v, dict):
            if "$id" in v:
                target = get(*v["$id"])
                if target is not None and getattr(s, i) != target:
                    setattr(s, i, target)
            elif "$set" in v:
                if set(v["$set"]) != getattr(s, i):
                    setattr(s, i, set(v["$set"]))
            elif (sub := getattr(s, i)) is not None:
                load(sub, v)
                if "$ramp" in v:
                    _load_ramp(sub, v["$ramp"])
                if "$curves" in v:
                    _load_curves(sub, v["$curves"])
        elif isinstance(v, list):
            now = [x if isinstance(x, (bool, int, float)) else list(x) for x in getattr(s, i)]
            if now != v:
                setattr(s, i, v)
        elif p.type == 'POINTER' or getattr(s, i) != v:
            if v is not None or getattr(s, i) is not None:
                setattr(s, i, v)
    except (AttributeError, TypeError, ValueError, RuntimeError):
        return False
    return True


def _load_ramp(ramp, elements):
    if [[e.position, *e.color] for e in ramp.elements] == elements or not elements:
        return
    while len(ramp.elements) > len(elements):
        ramp.elements.remove(ramp.elements[-1])
    while len(ramp.elements) < len(elements):
        ramp.elements.new(1.0)
    for e, (pos, *color) in zip(ramp.elements, elements):
        e.position, e.color = pos, color


def _load_curves(mapping, curves):
    changed = False
    for c, points in zip(mapping.curves, curves):
        if [[*pt.location, pt.handle_type] for pt in c.points] == points or len(points) < 2:
            continue
        changed = True
        while len(c.points) > len(points):
            c.points.remove(c.points[-1])
        while len(c.points) < len(points):
            c.points.new(1.0, 1.0)
        for pt, (x, y, handle) in zip(c.points, points):
            pt.location, pt.handle_type = (x, y), handle
    if changed:
        mapping.update()


# Arbres de nœuds : les valeurs sont écrites une à une ; une autre structure demande la donnée entière.

def dump_tree(tree):
    nodes = {n.name: [n.bl_idname, n.parent.name if n.parent else "", dump(n, NODE_SKIP),
                      [_socket(x) for x in n.inputs], [_socket(x) for x in n.outputs]] for n in tree.nodes}
    links = sorted([l.from_node.name, l.from_socket.identifier, l.to_node.name, l.to_socket.identifier]
                   for l in tree.links)
    face = [[x.item_type, getattr(x, "socket_type", ""), getattr(x, "in_out", ""), x.name]
            for x in tree.interface.items_tree] if tree.interface else []
    return {"nodes": nodes, "links": links, "face": face}


def _socket(s):
    d = {"hide": s.hide}
    v = getattr(s, "default_value", None)
    if isinstance(v, ID):
        d["default_value"] = {"$id": [kind_of(v), v.name]} if kind_of(v) else None
    elif isinstance(v, (bool, int, float, str)):
        d["default_value"] = v
    elif v is not None:
        try:
            d["default_value"] = list(v)
        except TypeError:
            pass
    return d


def tree_shape(t):
    return [{n: [d[0], d[1], len(d[3]), len(d[4])] for n, d in t["nodes"].items()}, t["links"], t["face"]]


def load_tree(tree, data):
    if tree_shape(dump_tree(tree)) != tree_shape(data):
        return False
    for name, (_idname, _parent, props, inputs, outputs) in data["nodes"].items():
        node = tree.nodes[name]
        load(node, props)
        for sockets, values in ((node.inputs, inputs), (node.outputs, outputs)):
            for s, v in zip(sockets, values):
                load(s, v)
    return True


def dump_id(id_):
    d = {"p": dump(id_)}
    tree = id_ if isinstance(id_, bpy.types.NodeTree) else getattr(id_, "node_tree", None)
    if tree is not None:
        d["tree"] = dump_tree(tree)
    return d


def load_id(id_, data):
    tree = id_ if isinstance(id_, bpy.types.NodeTree) else getattr(id_, "node_tree", None)
    if (tree is None) != ("tree" not in data):
        return False
    if tree is not None and not load_tree(tree, data["tree"]):
        return False
    load(id_, data["p"])
    return True


def deep(s, seen=None, depth=0):
    """L'empreinte d'une donnée entière, sous-éléments compris (courbes, os, clés, dessins…)."""
    seen = set() if seen is None else seen
    out = [dump(s)]
    if depth > 9:
        return out
    for p in s.bl_rna.properties:
        i = p.identifier
        if i in SKIP or p.type not in {'COLLECTION', 'POINTER'}:
            continue
        try:
            v = getattr(s, i)
        except (AttributeError, RuntimeError):
            continue
        items = v if p.type == 'COLLECTION' else ((v,) if v is not None and p.is_readonly else ())
        for x in items:
            if isinstance(x, ID) or not hasattr(x, "bl_rna"):
                continue
            key = (x.as_pointer(), type(x).__name__)
            if key not in seen:
                seen.add(key)
                out.append([i, getattr(x, "name", ""), deep(x, seen, depth + 1)])
    return out


# -----------------------------------------------------------------------------
# Maillages : des tableaux bruts, sans passer par un fichier.

def _read(items, field, dtype, width):
    a = np.empty(len(items) * width, dtype)
    if len(a):
        items.foreach_get(field, a)
    return a


def mesh_users(mesh):
    return [o for o in bpy.data.objects if o.data == mesh]


def mesh_busy(mesh):
    """En cours d'édition ou de sculpture ici : ce qui arrive attend la fin."""
    return any(o.mode != 'OBJECT' for o in mesh_users(mesh))


def mesh_simple(mesh):
    """Poids et clés de forme passent par un fichier .blend : les tableaux ne les portent pas."""
    return not mesh.shape_keys and not any(o.vertex_groups for o in mesh_users(mesh))


def mesh_read(mesh):
    """(description, tableaux) ; le premier tableau est toujours la position des points."""
    if not mesh.is_editmode:
        return _mesh_read(mesh, mesh)
    # En mode édition, les tableaux du maillage sont vides : une copie est tirée de l'édition en cours.
    copy = bpy.data.meshes.new(".live")
    try:
        bmesh.from_edit_mesh(mesh).to_mesh(copy)
        return _mesh_read(copy, mesh)
    finally:
        bpy.data.meshes.remove(copy)


def _mesh_read(mesh, source):
    verts = _read(mesh.vertices, "co", np.float32, 3)
    topo = [_read(mesh.edges, "vertices", np.int32, 2), _read(mesh.loops, "vertex_index", np.int32, 1),
            _read(mesh.polygons, "loop_total", np.int32, 1)]
    attrs, arrays = [], []
    for a in mesh.attributes:
        if a.name == "position" or a.is_internal or a.data_type not in ATTRS:
            continue
        field, dtype, width = ATTRS[a.data_type]
        attrs.append([a.name, a.domain, a.data_type])
        arrays.append(_read(a.data, field, dtype, width))
    uvs = mesh.uv_layers
    colors = mesh.color_attributes
    d = {
        "size": [len(mesh.vertices), len(mesh.edges), len(mesh.loops), len(mesh.polygons)],
        "attrs": attrs,
        "mats": [m.name if m else None for m in source.materials],
        "uv": [uvs.active.name if uvs.active else "",
               next((u.name for u in uvs if u.active_render), "")],
        "color": [colors.active_color_name, colors.default_color_name],
        "topo": digest(*topo),
    }
    d["rest"] = digest(d, *arrays)
    return d, [verts, *topo, *arrays]


def mesh_weights(mesh):
    """Poids et clés de forme, pour l'empreinte seulement."""
    parts = []
    if mesh.shape_keys:
        for k in mesh.shape_keys.key_blocks:
            parts += [k.name, _read(k.points, "co", np.float32, 3)]
    if not mesh_simple(mesh) and len(mesh.vertices) <= 60000:
        flat = array.array("f")
        for v in mesh.vertices:
            for g in v.groups:
                flat.append(g.group)
                flat.append(g.weight)
            flat.append(-1.0)
        parts.append(flat.tobytes())
    return parts


def mesh_digest(mesh, d, verts):
    return digest(d["rest"], verts, *mesh_weights(mesh))


def mesh_write(mesh, d, payload):
    v, e, l, f = d["size"]
    view, at = memoryview(payload), 0

    def take(count, dtype):
        nonlocal at
        size = count * np.dtype(dtype).itemsize
        if at + size > len(view):
            raise ValueError("maillage incomplet")
        a = np.frombuffer(view[at:at + size], dtype)
        at += size
        return a

    verts = take(v * 3, np.float32)
    if d.get("moved"):
        mesh.vertices.foreach_set("co", verts)
        mesh.update()
        return
    edges, corners, totals = take(e * 2, np.int32), take(l, np.int32), take(f, np.int32)
    if (len(corners) and not 0 <= corners.min() <= corners.max() < v) or \
       (len(edges) and not 0 <= edges.min() <= edges.max() < v) or \
       totals.sum() != l or (len(totals) and totals.min() < 3):
        raise ValueError("maillage incohérent")
    sizes = {"POINT": v, "EDGE": e, "CORNER": l, "FACE": f}
    mesh.clear_geometry()
    mesh.vertices.add(v)
    mesh.edges.add(e)
    mesh.loops.add(l)
    mesh.polygons.add(f)
    mesh.vertices.foreach_set("co", verts)
    if e:
        mesh.edges.foreach_set("vertices", edges)
    if f:
        mesh.loops.foreach_set("vertex_index", corners)
        starts = np.zeros(f, np.int32)
        np.cumsum(totals[:-1], out=starts[1:])
        mesh.polygons.foreach_set("loop_start", starts)
    mesh.update(calc_edges=False, calc_edges_loose=True)
    for name, domain, kind in d["attrs"]:
        field, dtype, width = ATTRS[kind]
        values = take(sizes[domain] * width, dtype)
        a = mesh.attributes.get(name)
        if a is not None and (a.domain != domain or a.data_type != kind):
            mesh.attributes.remove(a)
            a = None
        if a is None:
            a = mesh.attributes.new(name, kind, domain)
        if len(values):
            a.data.foreach_set(field, values)
    mesh.validate()
    active, render = d["uv"]
    for u in mesh.uv_layers:
        if u.name == render:
            u.active_render = True
    if active in mesh.uv_layers:
        mesh.uv_layers.active = mesh.uv_layers[active]
    mesh.color_attributes.active_color_name, mesh.color_attributes.default_color_name = d["color"]
    materials_write(mesh, d["mats"])
    mesh.update()


def materials_write(data, names):
    if [m.name if m else None for m in data.materials] != names:
        data.materials.clear()
        for n in names:
            data.materials.append(bpy.data.materials.get(n) if n else None)


# -----------------------------------------------------------------------------
# Autres données : un petit fichier .blend, chargé puis mis à la place de l'ancienne.

def _temp(suffix=".blend"):
    fd, path = tempfile.mkstemp(suffix, "live_", bpy.app.tempdir or None)
    os.close(fd)
    return path


def blob_read(id_):
    path = _temp()
    try:
        bpy.data.libraries.write(path, {id_}, path_remap='ABSOLUTE', compress=False)
        with open(path, "rb") as fh:
            return fh.read()
    finally:
        os.unlink(path)


def blob_write(kind, name, payload):
    """Remplace (ou crée) `name` ; les données amenées avec elle laissent la place à celles d'ici."""
    path = _temp()
    found, old = {}, {}
    try:
        with open(path, "wb") as fh:
            fh.write(payload)
        with bpy.data.libraries.load(path, link=False) as (src, dst):
            for k in dir(src):
                names = list(getattr(src, k))
                if names and isinstance(getattr(bpy.data, k, None), bpy.types.bpy_prop_collection):
                    found[k] = names
                    old[k] = [getattr(bpy.data, k).get(n) for n in names]
                    setattr(dst, k, list(names))
        doomed = []
        done = False
        for k, names in found.items():
            for n, before, new in zip(names, old[k], getattr(dst, k)):
                if new is None:
                    continue
                if (k, n) == (kind, name):
                    done = True
                    if before is not None:
                        new.use_fake_user = before.use_fake_user
                        before.user_remap(new)
                        doomed.append(before)
                elif before is not None:
                    new.user_remap(before)
                    doomed.append(new)
        targets = [(getattr(dst, k)[names.index(n)], n) for k, names in found.items() for n in names
                   if (k, n) == (kind, name) or old[k][names.index(n)] is None]
        if doomed:
            bpy.data.batch_remove(doomed)
        for new, n in targets:
            if new is not None and new.name != n:
                new.name = n
        return done
    finally:
        os.unlink(path)


# -----------------------------------------------------------------------------
# Objets, collections, scène.

def _pose(o):
    return {b.name: transform(b) for b in o.pose.bones} if o.pose else None


def transform(o):
    return [list(o.location), o.rotation_mode, list(o.rotation_quaternion), list(o.rotation_euler),
            list(o.rotation_axis_angle), list(o.scale)]


def transform_write(o, t):
    if transform(o) != t:
        o.location = t[0]
        o.rotation_mode = t[1]
        o.rotation_quaternion, o.rotation_euler, o.rotation_axis_angle, o.scale = t[2:]


def moved(o):
    return [transform(o), _pose(o)]


def moved_write(o, d):
    transform_write(o, d[0])
    for name, t in (d[1] or {}).items():
        if b := o.pose.bones.get(name) if o.pose else None:
            transform_write(b, t)


def _ref(id_):
    return [kind_of(id_), id_.name] if id_ and kind_of(id_) else None


def object_read(o):
    anim = o.animation_data
    return {
        "type": o.type, "data": _ref(o.data), "p": dump(o, OBJECT_SKIP), "parent": o.parent.name if o.parent else None,
        "ptype": o.parent_type, "pbone": o.parent_bone, "pinv": [list(r) for r in o.matrix_parent_inverse],
        "mods": [[m.name, m.type, dump(m)] for m in o.modifiers],
        "cons": [[c.name, c.type, dump(c)] for c in o.constraints],
        "slots": [[s.link, s.material.name if s.material else None] for s in o.material_slots],
        "action": [anim.action.name, anim.last_slot_identifier] if anim and anim.action else None,
        "keys": {k.name: k.value for k in o.data.shape_keys.key_blocks}
        if getattr(o.data, "shape_keys", None) else None,
        "hidden": o.hide_get(),
    }


def object_new(name, d):
    data = get(*d["data"]) if d["data"] else None
    if data is None and d["type"] != 'EMPTY':
        return None
    o = bpy.data.objects.new(name, data)
    if o.name != name:
        o.name = name
    return o


def _stack(items, wanted, new):
    """Modificateurs ou contraintes : même liste, dans le même ordre, puis leurs réglages."""
    if [[x.name, x.type] for x in items] != [w[:2] for w in wanted]:
        keep = {(w[0], w[1]) for w in wanted}
        for x in list(items):
            if (x.name, x.type) not in keep:
                items.remove(x)
        for name, kind, _d in wanted:
            if name not in items:
                x = new(name, kind)
                if x is not None:
                    x.name = name
        for i, (name, _kind, _d) in enumerate(wanted):
            at = items.find(name)
            if at not in {-1, i} and i < len(items):
                items.move(at, i)
    for name, _kind, d in wanted:
        if name in items:
            load(items[name], d)


def object_write(o, d):
    if d["data"] and (data := get(*d["data"])) is not None and o.data != data and o.mode == 'OBJECT':
        o.data = data
    parent = bpy.data.objects.get(d["parent"]) if d["parent"] else None
    if o.parent != parent:
        o.parent = parent
    if parent is not None:
        load(o, {"parent_type": d["ptype"], "parent_bone": d["pbone"]})
        if [list(r) for r in o.matrix_parent_inverse] != d["pinv"]:
            o.matrix_parent_inverse = d["pinv"]
    load(o, d["p"])
    _stack(o.modifiers, d["mods"], lambda n, t: o.modifiers.new(n, t))
    _stack(o.constraints, d["cons"], lambda _n, t: o.constraints.new(t))
    for s, (link, mat) in zip(o.material_slots, d["slots"]):
        if s.link != link:
            s.link = link
        mat = bpy.data.materials.get(mat) if mat else None
        if s.material != mat:
            s.material = mat
    if d["action"]:
        action = bpy.data.actions.get(d["action"][0])
        if action is not None:
            anim = o.animation_data_create()
            if anim.action != action:
                anim.action = action
            slot = action.slots.get(d["action"][1])
            if slot is not None and anim.action_slot != slot:
                anim.action_slot = slot
    elif o.animation_data and o.animation_data.action:
        o.animation_data.action = None
    if d["keys"] and getattr(o.data, "shape_keys", None):
        for name, value in d["keys"].items():
            k = o.data.shape_keys.key_blocks.get(name)
            if k is not None and k.value != value:
                k.value = value
    try:
        if o.hide_get() != d["hidden"]:
            o.hide_set(d["hidden"])
    except RuntimeError:
        pass  # Pas dans ce calque de vue.


def collections_read(scene):
    def one(c):
        return [[o.name for o in c.objects if o.library is None], [x.name for x in c.children if x.library is None],
                c.hide_viewport, c.hide_render, c.color_tag]
    return {"": one(scene.collection)[:2] + [False, False, 'NONE'],
            **{c.name: one(c) for c in local("collections")}}


def collections_write(scene, d):
    for name in d:
        if name and name not in bpy.data.collections:
            bpy.data.collections.new(name)
    for name, (objects, children, hide_v, hide_r, tag) in d.items():
        c = bpy.data.collections.get(name) if name else scene.collection
        if c is None:
            continue
        for coll, wanted, data in ((c.objects, objects, bpy.data.objects),
                                   (c.children, children, bpy.data.collections)):
            now = {x.name for x in coll}
            for n in wanted:
                if n not in now and (x := data.get(n)) is not None:
                    try:
                        coll.link(x)
                    except RuntimeError:
                        pass
            for n in now.difference(wanted):
                if data[n].library is None:
                    coll.unlink(data[n])
        if name:
            load(c, {"hide_viewport": hide_v, "hide_render": hide_r, "color_tag": tag})


SCENE_FIELDS = ("frame_start", "frame_end", "frame_step", "use_nodes")
RENDER_FIELDS = ("engine", "resolution_x", "resolution_y", "resolution_percentage", "fps", "fps_base",
                 "film_transparent")


def scene_read(scene):
    return {
        "p": {k: getattr(scene, k) for k in SCENE_FIELDS if hasattr(scene, k)},
        "render": {k: getattr(scene.render, k) for k in RENDER_FIELDS if hasattr(scene.render, k)},
        "view": dump(scene.view_settings), "unit": dump(scene.unit_settings),
        "camera": scene.camera.name if scene.camera else None,
        "world": scene.world.name if scene.world else None,
    }


def scene_write(scene, d):
    load(scene, d["p"])
    load(scene.render, d["render"])
    load(scene.view_settings, d["view"])
    load(scene.unit_settings, d["unit"])
    camera = bpy.data.objects.get(d["camera"]) if d["camera"] else None
    if scene.camera != camera:
        scene.camera = camera
    world = bpy.data.worlds.get(d["world"]) if d["world"] else None
    if scene.world != world:
        scene.world = world


# -----------------------------------------------------------------------------
# Images : leurs pixels voyagent à part, une fois.

def images_missing():
    out = []
    for img in local("images"):
        if img.source == 'FILE' and not img.packed_file and img.filepath:
            path = bpy.path.abspath(img.filepath)
            if not os.path.isfile(path):
                out.append(img.name)
    return out


def image_read(name, limit=256 << 20):
    img = bpy.data.images.get(name)
    if img is None:
        return None
    if img.packed_file:
        return bytes(img.packed_file.data)
    path = bpy.path.abspath(img.filepath)
    if not os.path.isfile(path) or os.path.getsize(path) > limit:
        return None
    with open(path, "rb") as fh:
        return fh.read()


def image_write(name, payload):
    img = bpy.data.images.get(name)
    if img is not None and not img.packed_file:
        img.pack(data=bytes(payload), data_len=len(payload))
        img.update_tag()
