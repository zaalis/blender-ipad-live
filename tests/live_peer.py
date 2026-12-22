"""Un des deux côtés du test de Blender Live (voir run_live.py) : blender -b -P live_peer.py -- rôle dossier port"""
import json, os, sys, time, traceback
import bpy, numpy as np
role, folder, port = sys.argv[sys.argv.index("--") + 1:][:3]
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import blender_live as bl
from blender_live import sync, link as net
PC = role == "pc"
bl.IS_IPAD = not PC
bl.config_read = lambda: {}
bl.config_write = lambda **k: None
bl.live_folder = lambda: folder
if not PC:  # Sur l'iPad, les fichiers de l'ordinateur n'existent pas.
    sync.images_missing = lambda: [i.name for i in sync.local("images") if i.source == 'FILE' and not i.packed_file]
bl.register()
bl.session = bl.Session(not PC, "ABCD-EFGH-JKLM", "127.0.0.1", False, int(port))
D, S = bpy.data, lambda: bl.session


def pump(sec=0.5, until=None):
    end = time.time() + sec
    while time.time() < end:
        bpy.context.view_layer.update()
        S().tick()
        if until and until():
            return True
        time.sleep(0.004)
    return until is None


def state():
    """Tout ce qui doit être identique des deux côtés."""
    out = {"xf": {o.name: sync.moved(o) for o in D.objects}, "obj": {o.name: sync.object_read(o) for o in D.objects},
           "cols": sync.collections_read(bpy.context.scene), "scn": sync.scene_read(bpy.context.scene),
           "frame": bpy.context.scene.frame_current}
    for k in sync.TREES:
        out[k] = {x.name: sync.dump_id(x) for x in sync.local(k)}
    for k in sync.BLOBS:
        out[k] = {x.name: sync.digest(sync.deep(x)) for x in sync.local(k)}
    out["meshes"] = {}
    for m in sync.local("meshes"):
        d, a = sync.mesh_read(m)
        out["meshes"][m.name] = [d["size"], d["attrs"], d["mats"], d["uv"], sync.digest(d["rest"], a[0], *sync.mesh_weights(m))]
    out["images"] = {i.name: [list(i.size), bool(i.packed_file) or os.path.isfile(bpy.path.abspath(i.filepath))] for i in D.images if i.source == 'FILE'}
    return json.loads(json.dumps(out))


def barrier(name):
    """Attend que tout soit calme des deux côtés, puis écrit l'état."""
    open(f"{folder}/{role}.{name}.at", "w").close()
    other = f"{folder}/{'ipad' if PC else 'pc'}.{name}.at"
    if not pump(9, lambda: os.path.exists(other)):
        raise RuntimeError("l'autre côté n'est pas arrivé à " + name)
    pump(0.9)
    sent = S().seq
    pump(0.6)
    json.dump({"state": state(), "echo": S().seq - sent, "status": S().status, "error": S().error},
              open(f"{folder}/{role}.{name}.tmp", "w"))
    os.replace(f"{folder}/{role}.{name}.tmp", f"{folder}/{role}.{name}.json")
    open(f"{folder}/{role}.{name}.done", "w").close()
    other = other[:-3] + ".done"
    pump(9, lambda: os.path.exists(other))


def step(name, pc=None, ipad=None):
    bpy.context.view_layer.update()
    f = pc if PC else ipad
    if f:
        f()
        bpy.context.view_layer.update()
    barrier(name)


def make_scene():
    img = D.images.new("Tex", 64, 64); img.filepath_raw = f"{folder}/src_tex.png"; img.file_format = 'PNG'; img.save()
    D.images.remove(img)
    tex = D.images.load(f"{folder}/src_tex.png"); tex.name = "Tex"
    m = D.materials["Material"]; n = m.node_tree.nodes.new("ShaderNodeTexImage"); n.image = tex
    m.node_tree.links.new(n.outputs[0], m.node_tree.nodes["Principled BSDF"].inputs["Base Color"])
    ramp = m.node_tree.nodes.new("ShaderNodeValToRGB"); ramp.color_ramp.elements.new(0.3)
    arm = D.armatures.new("Rig"); o = D.objects.new("Rig", arm); bpy.context.collection.objects.link(o)
    bpy.context.view_layer.objects.active = o; bpy.ops.object.mode_set(mode='EDIT')
    b = arm.edit_bones.new("os"); b.tail = (0, 0, 1); bpy.ops.object.mode_set(mode='OBJECT')


def move(): D.objects["Cube"].location = (1, 2, 3); D.objects["Cube"].rotation_euler.z = 0.7
def ipad_move(): D.objects["Light"].location = (4, 4, 9); D.lights["Light"].energy = 321
def topo():
    bpy.context.view_layer.objects.active = D.objects["Cube"]
    bpy.ops.object.mode_set(mode='EDIT'); bpy.ops.mesh.select_all(action='SELECT'); bpy.ops.mesh.subdivide(number_cuts=3)
    pump(0.5)  # Envoyé pendant l'édition.
    bpy.ops.object.mode_set(mode='OBJECT')
def co():
    m = D.meshes["Cube"]; a = np.empty(len(m.vertices) * 3, np.float32); m.vertices.foreach_get("co", a)
    m.vertices.foreach_set("co", a * 1.25); m.update()
def add():
    bpy.ops.mesh.primitive_uv_sphere_add(location=(3, 0, 0)); o = bpy.context.object; o.name = "Boule"
    c = D.collections.new("Décor"); bpy.context.scene.collection.children.link(c); c.objects.link(o)
    o.parent = D.objects["Cube"]; o.modifiers.new("Lisse", 'SUBSURF').levels = 2; o.modifiers.new("Miroir", 'MIRROR')
    o.constraints.new('COPY_ROTATION').target = D.objects["Cube"]
    mat = D.materials.new("Rouge"); mat.node_tree.nodes["Principled BSDF"].inputs["Roughness"].default_value = 0.11
    o.data.materials.append(mat)
def ipad_add():
    bpy.ops.object.camera_add(location=(0, -9, 2)); bpy.context.object.name = "Cam iPad"; bpy.context.scene.camera = bpy.context.object
    bpy.ops.object.empty_add(); bpy.ops.curve.primitive_bezier_circle_add(); bpy.ops.object.text_add()
def values():
    t = D.materials["Material"].node_tree; t.nodes["Principled BSDF"].inputs["Metallic"].default_value = 0.8
    r = next(n for n in t.nodes if n.type == 'VALTORGB').color_ramp; r.elements[1].position = 0.42; r.elements[1].color = (1, 0, 0, 1)
def nodes():
    t = D.materials["Material"].node_tree; n = t.nodes.new("ShaderNodeTexNoise"); n.inputs["Scale"].default_value = 7
    t.links.new(n.outputs[0], t.nodes["Principled BSDF"].inputs["Roughness"])
def rename(): D.objects["Boule"].name = "Sphère"; D.materials["Rouge"].name = "Vermeil"; D.objects["Sphère"].modifiers.move(0, 1)
def gn():
    g = D.node_groups.new("Geo", "GeometryNodeTree"); g.interface.new_socket("Geometry", in_out='INPUT', socket_type='NodeSocketGeometry')
    g.interface.new_socket("Force", in_out='INPUT', socket_type='NodeSocketFloat'); g.interface.new_socket("Geometry", in_out='OUTPUT', socket_type='NodeSocketGeometry')
    a, b = g.nodes.new("NodeGroupInput"), g.nodes.new("NodeGroupOutput"); g.links.new(a.outputs[0], b.inputs[0])
    D.objects["Cube"].modifiers.new("GN", 'NODES').node_group = g
def rig():
    D.objects["Rig"].pose.bones["os"].location = (0, 0.5, 0)
    o = D.objects["Sphère"]; o.vertex_groups.new(name="os").add(list(range(50)), 0.5, 'REPLACE')
    o.data.update(); o.shape_key_add(name="Basis"); k = o.shape_key_add(name="Gros"); k.points[0].co = (0, 0, 5); k.value = 0.4
def anim(): o = D.objects["Cube"]; o.keyframe_insert("location", frame=1); o.location.x = 8; o.keyframe_insert("location", frame=20); bpy.context.scene.frame_set(10); bpy.context.scene.render.resolution_x = 1234
def delete(): D.objects.remove(D.objects["Sphère"]); D.materials.remove(D.materials["Vermeil"])
def conflict(): D.objects["Light"].location.x = 1.0 if PC else 2.0; D.objects["Light"].hide_render = PC
def cut(): S().link._wake_w.send(b"x"); S().link.epoch += 0; bl.CUT = True


def offline():
    """Coupure : chaque côté change autre chose, puis la liaison revient."""
    s = S(); s.link.stop(); s.link = type("Off", (), {"connected": False, "inbox": [], "epoch": 0, "status": "", "pending": 0, "send": lambda *a, **k: False})()
    if PC: D.objects["Cube"].location.y = -5
    else: D.objects["Rig"].location.y = 6
    bpy.context.view_layer.update()
    for _ in range(20): s.tick(); time.sleep(0.01)
    time.sleep(0.5)
    s.epoch = 0; s.link = net.Link(not PC, "ABCD-EFGH-JKLM", "127.0.0.1", False, int(port))
    pump(12, lambda: s.link.connected and s.ready and s.epoch == s.link.epoch)


try:
    if PC:
        make_scene()
        assert pump(20, lambda: S().ready), S().status
    else:
        assert pump(30, lambda: S().ready), S().status
    step("01_scene")
    assert PC or (D.images["Tex"].packed_file and list(D.images["Tex"].size) == [64, 64]), "texture non reçue"
    step("02_move", move)
    step("03_ipad_move", None, ipad_move)
    step("04_topology", topo)
    step("05_ipad_positions", None, co)
    step("06_add", add)
    step("07_ipad_add", None, ipad_add)
    step("08_values", values)
    step("09_ipad_nodes", None, nodes)
    step("10_rename", rename)
    step("11_ipad_rename", None, lambda: setattr(D.objects["Cam iPad"], "name", "Cam 2"))
    step("12_geonodes", gn)
    step("13_ipad_rig", None, rig)
    step("14_anim", anim)
    step("15_conflict", conflict, conflict)
    step("16_offline", offline, offline)
    step("17_ipad_delete", None, delete)
    print("PEER-OK", role, "sent", S().link.sent, "received", S().link.received)
except Exception:
    traceback.print_exc()
    print("PEER-FAIL", role, S().status, S().error)
finally:
    bl.unregister()
