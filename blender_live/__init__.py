# SPDX-License-Identifier: GPL-3.0-or-later
"""Blender Live : la scène de l'ordinateur et celle de l'iPad, tenues identiques en temps réel."""

bl_info = {
    "name": "Blender Live",
    "author": "zaalis",
    "version": (1, 0, 0),
    "blender": (5, 3, 0),
    "location": "Vue 3D > Barre latérale > Live",
    "description": "Partage la scène en direct entre Blender sur l'ordinateur et Blender sur l'iPad",
    "category": "3D View",
}

import collections
import json
import os
import platform
import secrets
import sys
import time
import traceback

import bpy
from bpy.app.handlers import persistent

from . import link as net
from . import sync

# Selon la façon dont Python est compilé, l'iPad se déclare « ios » ou « darwin ».
IS_IPAD = sys.platform == 'ios' or platform.machine().startswith(("iPhone", "iPad"))
QUEUE_LIMIT = 2 << 20  # Octets en attente d'envoi au-delà desquels les changements se regroupent.
BUDGET = 0.010  # Secondes de travail par passage, pour laisser l'affichage fluide.


# -----------------------------------------------------------------------------
# Réglages gardés d'une fois sur l'autre.

def _config_path():
    return os.path.join(bpy.utils.user_resource('CONFIG', create=True), "blender_live.json")


def config_read():
    try:
        with open(_config_path(), encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def config_write(**values):
    data = {**config_read(), **values}
    path = _config_path()
    with open(path + ".tmp", "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(path + ".tmp", path)


def live_folder():
    """Sur l'iPad : Fichiers > Sur mon iPad > Blender > Live."""
    base = os.path.join(os.path.expanduser("~"), "Documents") if IS_IPAD else bpy.app.tempdir
    path = os.path.join(base, "Live")
    os.makedirs(path, exist_ok=True)
    return path


def journal(text):
    """Sur l'iPad : ce que fait Live, dans Fichiers > Blender > Live > journal.txt."""
    if not IS_IPAD:
        return
    try:
        path = os.path.join(live_folder(), "journal.txt")
        if os.path.exists(path) and os.path.getsize(path) > 200_000:
            os.replace(path, path + ".old")
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(time.strftime("%d/%m %H:%M:%S ") + text + "\n")
    except OSError:
        pass  # Le journal ne doit jamais gêner la liaison.


def _window_override():
    wm = bpy.context.window_manager
    return bpy.context.temp_override(window=wm.windows[0]) if wm.windows else bpy.context.temp_override()


def _playing():
    return any(w.screen.is_animation_playing for w in bpy.context.window_manager.windows)


# -----------------------------------------------------------------------------

class Session:
    """Une liaison. L'ordinateur (`server` faux) a le dernier mot si les deux côtés changent la même chose."""

    def __init__(self, server, code, host="", wifi=False, port=net.PORT):
        self.server = server
        self.link = net.Link(server, code, host, wifi, port)
        self.epoch = 0
        self.sid = ""
        self.ready = False
        self.resend = False  # Un autre fichier a été ouvert sur l'ordinateur.
        self.error = ""
        self.applying = False
        self.active = 0.0  # Dernier changement, dans un sens ou dans l'autre.
        self.seq = 0
        self.shown = ""  # L'état affiché dans le panneau.
        self.unacked = collections.deque()  # (numéro, clé ou message)
        self.to_ack = 0
        self.heard = 0.0  # Depuis quand on attend un accusé de l'autre côté.
        self.opening = False  # La scène est partie, l'iPad n'a pas encore dit l'avoir ouverte.
        self.reset()

    def reset(self):
        self.dirty = {}
        self.moved = {}
        self.known = {}
        self.rest = {}  # Maillage : (faces et attributs) d'ici, et si l'autre côté a les mêmes.
        self.shared = set()
        self.held = {}
        self.cool = {}
        self.images = set()
        self.ids = self.read_ids()
        self.scan_due = 0.0
        self.changed = False
        self.frame = bpy.context.scene.frame_current if bpy.context.scene else 0

    @property
    def status(self):
        if self.error:
            return self.error
        if self.link.connected and not self.ready:
            return "Chargement de la scène…"
        if self.link.connected and self.unacked and time.monotonic() - self.heard > 5.0:
            return "L'autre côté ne répond pas (occupé ou figé)"
        if self.link.connected and self.opening:
            # Une app iPad plus ancienne accuse réception sans jamais confirmer l'ouverture.
            return "L'iPad ouvre la scène…" if self.unacked else "Ouverture non confirmée (app iPad à mettre à jour)"
        return "En direct" if self.ready and self.link.connected else self.link.status

    # Envoi.

    def send(self, header, *buffers, key=None):
        self.seq += 1
        header["q"] = self.seq
        if self.link.send(header, *buffers):
            if not self.unacked:
                self.heard = time.monotonic()
            self.unacked.append((self.seq, key if key else header))
            self.active = time.monotonic()
            return True
        return False

    def hello(self):
        self.link.send({"t": "hello", "sid": self.sid, "v": list(bpy.app.version[:2]),
                        "name": bpy.app.version_string})

    def send_scene(self):
        """La scène entière, une fois ; ensuite, seuls les changements voyagent."""
        path = sync._temp()
        self.applying = True
        try:
            bpy.ops.wm.save_as_mainfile(filepath=path, copy=True, compress=True, check_existing=False)
            with open(path, "rb") as fh:
                data = fh.read()
        finally:
            self.applying = False
            for p in (path, path + "1"):
                if os.path.exists(p):
                    os.unlink(p)
        self.sid = secrets.token_hex(8)
        self.unacked.clear()
        self.reset()
        self.share_all()
        name = os.path.splitext(os.path.basename(bpy.data.filepath))[0] or "Scène"
        self.opening = self.send({"t": "scene", "sid": self.sid, "name": name, "scene": bpy.context.scene.name}, data)
        self.ready = True

    def share_all(self):
        self.shared = {(k, x.name) for k in sync.KINDS for x in sync.local(k)}
        # Les deux côtés partent du même fichier : ce qui est lu maintenant est connu de l'autre.
        self.known[("cols", "")] = sync.digest(sync.collections_read(bpy.context.scene))
        self.known[("scn", "")] = sync.digest(sync.scene_read(bpy.context.scene))

    # Ce qui a changé ici.

    @staticmethod
    def read_ids():
        return {k: {x.session_uid: x.name for x in sync.local(k)} for k in (*sync.KINDS, "collections")}

    def note(self, depsgraph):
        self.changed = True
        for u in depsgraph.updates:
            id_ = u.id.original if hasattr(u.id, "original") else u.id
            if id_ is None or id_.library is not None:
                continue
            if isinstance(id_, bpy.types.Object):
                self.moved[id_.name] = None  # (Une pose change sans que l'objet soit dit déplacé.)
                self.dirty[("objects", id_.name)] = None
                if u.is_updated_geometry and id_.data is not None and id_.data.library is None:
                    if kind := sync.kind_of(id_.data):
                        self.dirty[(kind, id_.data.name)] = None
            elif isinstance(id_, bpy.types.Key):
                if (kind := sync.kind_of(id_.user)) == "meshes":
                    self.dirty[(kind, id_.user.name)] = None
            elif not id_.is_embedded_data:
                kind = sync.kind_of(id_)
                if kind in sync.RANK:
                    self.dirty[(kind, id_.name)] = None
            else:
                # Un arbre de nœuds intégré : son propriétaire est annoncé aussi, sauf exception.
                for kind in ("materials", "worlds", "lights"):
                    for x in sync.local(kind):
                        if getattr(x, "node_tree", None) == id_:
                            self.dirty[(kind, x.name)] = None

    def scan(self):
        """Ce qui a été créé, renommé ou supprimé ; collections et réglages de scène."""
        now = self.read_ids()
        gone = []
        for kind, items in now.items():
            before = self.ids.get(kind, {})
            if items == before:
                continue
            names = set(items.values())
            for uid, name in items.items():
                old = before.get(uid)
                if old is None:
                    if kind != "collections":
                        self.dirty[(kind, name)] = None
                        self.moved.update({name: None} if kind == "objects" else {})
                elif old != name:
                    self.send({"t": "mv", "k": kind, "a": old, "b": name})
                    self.rename(kind, old, name)
            gone += [[kind, n] for uid, n in before.items() if uid not in items and n not in names]
        self.ids = now
        for kind, name in gone:
            self.forget(kind, name)
        if gone:
            self.send({"t": "rm", "ids": gone})

    def rename(self, kind, a, b):
        for d in (self.known, self.cool, self.dirty):
            if (kind, a) in d:
                d[(kind, b)] = d.pop((kind, a))
        if (kind, a) in self.shared:
            self.shared.discard((kind, a))
            self.shared.add((kind, b))
        if kind == "meshes" and a in self.rest:
            self.rest[b] = self.rest.pop(a)
        if kind == "objects":
            if ("xf", a) in self.known:
                self.known[("xf", b)] = self.known.pop(("xf", a))
            if a in self.moved:
                self.moved[b] = self.moved.pop(a)

    def forget(self, kind, name):
        for d in (self.known, self.cool, self.dirty, self.held):
            d.pop((kind, name), None)
        self.shared.discard((kind, name))
        if kind == "meshes":
            self.rest.pop(name, None)
        if kind == "objects":
            self.moved.pop(name, None)
            self.known.pop(("xf", name), None)

    def flush(self):
        """Envoie ce qui a changé, dans la limite du temps et du débit ; le reste attend son tour."""
        start = time.monotonic()
        if self.link.pending > QUEUE_LIMIT:
            return
        playing = _playing()
        if self.moved and not playing:
            batch = {}
            for name in self.moved:
                o = bpy.data.objects.get(name)
                if o is None or ("objects", name) not in self.shared:
                    continue
                d = sync.moved(o)
                h = sync.digest(d)
                if self.known.get(("xf", name)) != h:
                    self.known[("xf", name)] = h
                    batch[name] = d
            self.moved = {n: None for n in self.moved if ("objects", n) not in self.shared
                          and n in bpy.data.objects}
            if batch:
                self.send({"t": "xf", "o": batch}, key=("xf", tuple(batch)))
        for key in sorted(self.dirty, key=lambda k: sync.RANK[k[0]]):
            now = time.monotonic()
            if now - start > BUDGET or self.link.pending > QUEUE_LIMIT:
                return
            if self.cool.get(key, 0.0) > now or (playing and key[0] == "objects"):
                continue
            del self.dirty[key]
            self.send_one(*key)
            # Une donnée lourde est lue moins souvent : jamais plus d'un cinquième du temps.
            spent = time.monotonic() - now
            if spent > 0.004:
                self.cool[key] = now + spent * 5.0
        if self.changed and not self.dirty:
            self.changed = False
            scene = bpy.context.scene
            for t, read in (("cols", sync.collections_read), ("scn", sync.scene_read)):
                d = read(scene)
                h = sync.digest(d)
                if self.known.get((t, "")) != h:
                    self.known[(t, "")] = h
                    self.send({"t": t, "d": d}, key=(t, ""))
            if scene.frame_current != self.frame and not playing:
                self.frame = scene.frame_current
                self.send({"t": "frame", "f": self.frame}, key=("frame", ""))

    def send_one(self, kind, name):
        id_ = sync.get(kind, name)
        key = (kind, name)
        if id_ is None or id_.library is not None or not id_.users:
            return
        if kind == "meshes":
            self.send_mesh(id_, key)
            return
        if kind == "objects":
            d = sync.object_read(id_)
        elif kind in sync.TREES:
            d = sync.dump_id(id_)
        else:
            d = sync.deep(id_)
        h = sync.digest(d)
        if self.known.get(key) == h:
            return
        self.known[key] = h
        if kind == "objects":
            self.send({"t": "obj", "n": name, "d": d}, key=key)
            if key not in self.shared:
                self.moved[name] = None
        elif kind in sync.TREES and key in self.shared:
            self.send({"t": "props", "k": kind, "n": name, "d": d}, key=key)
        else:
            self.send({"t": "blend", "k": kind, "n": name}, sync.blob_read(id_), key=key)
        self.shared.add(key)

    def send_mesh(self, mesh, key):
        name = mesh.name
        d, arrays = sync.mesh_read(mesh)
        weights = sync.mesh_weights(mesh)
        h = sync.digest(d["rest"], arrays[0], *weights)
        if self.known.get(key) == h:
            return
        self.known[key] = h
        rest = sync.digest(d["rest"], *weights)
        same = self.rest.get(name) == rest and not mesh.shape_keys
        self.rest[name] = rest
        if same:
            self.send({"t": "mesh", "n": name, "d": {"size": d["size"], "topo": d["topo"], "moved": True}},
                      arrays[0].tobytes(), key=key)
        elif sync.mesh_simple(mesh):
            self.send({"t": "mesh", "n": name, "d": d}, *(a.tobytes() for a in arrays), key=key)
        else:
            self.send({"t": "blend", "k": "meshes", "n": name}, sync.blob_read(mesh), key=key)
        self.shared.add(key)

    # Ce qui arrive.

    def receive(self):
        """Applique ce qui est arrivé ; un état dépassé par un plus récent du même objet est sauté."""
        inbox = self.link.inbox
        if not inbox:
            return False
        if self.ready:
            self.scan()  # Avant d'appliquer, pour ne pas confondre les changements d'ici avec ceux de là-bas.
        start = time.monotonic()
        applied = False
        while inbox:
            epoch, head, payload = inbox.popleft()
            if epoch != self.epoch:
                continue
            if head.get("t") in {"mesh", "obj", "props"} and any(
                    h.get("t") == head["t"] and h.get("n") == head["n"] and h.get("k") == head.get("k")
                    and not (head["t"] == "mesh" and h["d"].get("moved") and not head["d"].get("moved"))
                    for _e, h, _p in list(inbox)[:64]):
                self.to_ack = max(self.to_ack, head.get("q", 0))
                continue
            self.applying = True
            try:
                applied |= bool(self.apply(head, payload))
            except Exception:
                traceback.print_exc()
                journal("échec {:s}\n{:s}".format(str(head.get("t")), traceback.format_exc()))
                self.error = "Un changement n'a pas pu être appliqué (voir la console)"
            finally:
                self.applying = False
            self.to_ack = max(self.to_ack, head.get("q", 0))
            if time.monotonic() - start > BUDGET * 2:
                break
        if applied:
            self.settle()
        if self.to_ack:
            self.link.send({"t": "ack", "q": self.to_ack})
            self.to_ack = 0
        self.active = time.monotonic()
        return True

    def settle(self):
        """Les mises à jour causées par l'autre côté ne doivent pas lui être renvoyées."""
        self.applying = True
        try:
            for layer in bpy.context.scene.view_layers:
                layer.update()
            self.ids = self.read_ids()
            self.known[("cols", "")] = sync.digest(sync.collections_read(bpy.context.scene))
        finally:
            self.applying = False

    def mine(self, key):
        """L'ordinateur a le dernier mot : sa version part, ou est déjà en route."""
        return not self.server and (key in self.dirty or any(k == key for _q, k in self.unacked))

    def my_moves(self):
        """Les objets déplacés ici dont la position part, ou n'est pas encore confirmée."""
        names = set(self.moved)
        for _q, key in self.unacked:
            if isinstance(key, tuple) and key[0] == "xf":
                names.update(key[1])
        return names

    def busy(self, kind, id_):
        if id_ is None:
            return False
        if kind == "objects":
            return id_.mode != 'OBJECT'
        return kind in {"meshes", *sync.BLOBS} and any(
            o.data == id_ and o.mode != 'OBJECT' for o in bpy.data.objects)

    def apply(self, m, payload):
        t = m.get("t")
        if t == "hello":
            return self.on_hello(m)
        if t == "ack":
            while self.unacked and self.unacked[0][0] <= m["q"]:
                self.unacked.popleft()
            self.heard = time.monotonic()
            return False
        if t == "opened":
            if m["sid"] == self.sid:
                self.opening, self.error = False, ""
            return False
        if t == "fail":
            self.opening = False
            self.error = "L'iPad n'a pas pu ouvrir la scène : " + m["msg"]
            return False
        if t == "scene":
            if self.server:
                journal("scène reçue : {:d} octets".format(len(payload)))
                try:
                    self.open_scene(m, payload)
                except Exception as ex:
                    self.link.send({"t": "fail", "msg": str(ex)[:200] or type(ex).__name__})
                    raise
                journal("scène ouverte : {:d} objets".format(len(bpy.data.objects)))
                self.link.send({"t": "opened", "sid": self.sid})
            return False
        if not self.ready:
            return False
        scene = bpy.context.scene
        if t == "xf":
            mine = set() if self.server else self.my_moves()
            for name, d in m["o"].items():
                o = bpy.data.objects.get(name)
                if o is not None and name not in mine:
                    sync.moved_write(o, d)
                    self.known[("xf", name)] = sync.digest(sync.moved(o))
        elif t in {"mesh", "obj", "props", "blend"}:
            kind = {"mesh": "meshes", "obj": "objects"}.get(t) or m["k"]
            if kind not in sync.RANK:
                return False
            key = (kind, m["n"])
            if self.mine(key):
                return False
            id_ = sync.get(*key)
            if self.busy(kind, id_):
                # Un simple déplacement ne remplace pas une forme complète en attente.
                was = self.held.get(key)
                if was and t == "mesh" and m["d"].get("moved") and not was[0]["d"].get("moved", False):
                    self.want(key)
                else:
                    self.held[key] = (m, payload)
                return False
            self.dirty.pop(key, None)
            if not getattr(self, "apply_" + t)(key, id_, m, payload):
                self.want(key)
                return False
            self.shared.add(key)
        elif t == "want":
            key = (m["k"], m["n"])
            if key[0] in sync.RANK:
                self.shared.discard(key)
                self.known.pop(key, None)
                self.rest.pop(m["n"], None) if key[0] == "meshes" else None
                self.dirty[key] = None
            return False
        elif t == "mv":
            id_ = sync.get(m["k"], m["a"])
            if id_ is not None:
                id_.name = m["b"]
                self.rename(m["k"], m["a"], m["b"])
        elif t == "rm":
            doomed = [x for k, n in m["ids"] if (x := sync.get(k, n)) is not None and not self.busy(k, x)]
            for k, n in m["ids"]:
                self.forget(k, n)
            bpy.data.batch_remove(doomed)
        elif t == "cols":
            if self.mine(("cols", "")):
                return False
            sync.collections_write(scene, m["d"])
        elif t == "scn":
            if self.mine(("scn", "")):
                return False
            sync.scene_write(scene, m["d"])
            self.known[("scn", "")] = sync.digest(sync.scene_read(scene))
        elif t == "frame":
            if not _playing():
                self.frame = int(m["f"])
                scene.frame_set(self.frame)
        elif t == "wimg":
            data = sync.image_read(m["n"])
            if data:
                self.send({"t": "img", "n": m["n"]}, data)
            return False
        elif t == "img":
            sync.image_write(m["n"], payload)
        return True

    def want(self, key):
        self.link.send({"t": "want", "k": key[0], "n": key[1]})

    def apply_mesh(self, key, mesh, m, payload):
        d = m["d"]
        if d.get("moved"):
            if mesh is None or mesh.shape_keys or sync.mesh_read(mesh)[0]["topo"] != d["topo"]:
                return False
        if mesh is None:
            mesh = bpy.data.meshes.new(key[1])
            if mesh.name != key[1]:
                mesh.name = key[1]
        sync.mesh_write(mesh, d, payload)
        self.learn_mesh(mesh)
        return True

    def learn_mesh(self, mesh):
        d, arrays = sync.mesh_read(mesh)
        weights = sync.mesh_weights(mesh)
        self.known[("meshes", mesh.name)] = sync.digest(d["rest"], arrays[0], *weights)
        self.rest[mesh.name] = sync.digest(d["rest"], *weights)

    def apply_obj(self, key, o, m, _payload):
        if o is None:
            o = sync.object_new(key[1], m["d"])
            if o is None:
                self.want(tuple(m["d"]["data"]))
                return False
        sync.object_write(o, m["d"])
        self.known[key] = sync.digest(sync.object_read(o))
        return True

    def apply_props(self, key, id_, m, _payload):
        if id_ is None or not sync.load_id(id_, m["d"]):
            return False
        self.known[key] = sync.digest(sync.dump_id(id_))
        return True

    def apply_blend(self, key, _id, m, payload):
        if not sync.blob_write(*key, payload):
            return True  # Rien à prendre dans l'envoi : le redemander tournerait en rond.
        id_ = sync.get(*key)
        if key[0] == "meshes":
            self.learn_mesh(id_)
        else:
            self.known[key] = sync.digest(sync.dump_id(id_) if key[0] in sync.TREES else sync.deep(id_))
        self.ask_images()
        return True

    def ask_images(self):
        for name in sync.images_missing():
            if name not in self.images:
                self.images.add(name)
                self.link.send({"t": "wimg", "n": name})

    def on_hello(self, m):
        if m["v"] != list(bpy.app.version[:2]):
            self.error = "Versions différentes : {:s} ici, {:s} là-bas".format(bpy.app.version_string, m["name"])
            return False
        self.error = ""
        if self.sid and m["sid"] == self.sid:
            # Coupure passagère : ce qui n'est pas arrivé repart, le reste est resté en place.
            pending, self.unacked = list(self.unacked), collections.deque()
            for _q, what in pending:
                if isinstance(what, dict):
                    if what["t"] in {"mv", "rm"}:
                        self.send({k: v for k, v in what.items() if k != "q"})
                elif what[0] == "xf":
                    for n in what[1]:
                        self.known.pop(("xf", n), None)
                        self.moved[n] = None
                else:
                    self.known.pop(what, None)
                    self.changed = True
                    if what[0] in sync.RANK:
                        self.dirty[what] = None
                        self.rest.pop(what[1], None) if what[0] == "meshes" else None
            self.ready = True
        elif not self.server:
            self.resend = True
        return False

    def open_scene(self, m, payload):
        folder = live_folder()
        if bpy.data.is_dirty and not self.sid:
            # Le travail non enregistré de l'iPad n'est jamais perdu.
            backup = time.strftime("Avant liaison %Y-%m-%d %H.%M.%S.blend")
            bpy.ops.wm.save_as_mainfile(filepath=os.path.join(folder, backup), copy=True, check_existing=False)
        name = "".join(c for c in m["name"] if c.isalnum() or c in " -_").strip()[:60] or "Scène"
        path = os.path.join(folder, name + ".blend")
        with open(path + ".part", "wb") as fh:
            fh.write(payload)
        os.replace(path + ".part", path)
        self.ready = False
        with _window_override():
            # Les scripts contenus dans un fichier reçu ne sont jamais lancés.
            bpy.ops.wm.open_mainfile(filepath=path, load_ui=False, use_scripts=False)
        scene = bpy.data.scenes.get(m["scene"])
        for w in bpy.context.window_manager.windows:
            if scene is not None and w.scene != scene:
                w.scene = scene
        self.unacked.clear()
        self.reset()
        self.share_all()
        self.sid = m["sid"]
        self.ready = True
        self.settle()
        self.ask_images()

    # Le battement.

    def tick(self):
        link = self.link
        if not link.connected:
            self.ready = False if not self.sid else self.ready
            if link.inbox:
                link.inbox.clear()
            return 1.0
        if link.epoch != self.epoch:
            self.epoch = link.epoch
            self.ready = False
            self.heard = time.monotonic()
            journal("connecté")
            self.hello()
        self.receive()
        if self.resend and not self.error:
            self.resend = False
            self.send_scene()
        if self.ready:
            now = time.monotonic()
            for key in [k for k in self.held if not self.busy(k[0], sync.get(*k))]:
                m, payload = self.held.pop(key)
                link.inbox.appendleft((self.epoch, m, payload))
            if self.changed or now >= self.scan_due:
                self.scan_due = now + 2.0
                self.scan()
            if self.changed or self.dirty or self.moved:
                self.flush()
        quiet = time.monotonic() - self.active
        # Au repos, la boucle de l'iPad doit pouvoir s'arrêter : c'est elle qui coûte la batterie.
        return 1 / 30 if quiet < 1.0 or link.inbox or self.dirty else 0.1 if quiet < 10.0 else 0.5


session = None


def _timer():
    if session is None:
        return None
    try:
        delay = session.tick()
        if session is not None and session.status != session.shown:
            session.shown = session.status
            _redraw()
        return delay
    except Exception:
        traceback.print_exc()
        if session is not None:
            session.applying = False
            session.error = "Erreur interne (voir la console)"
        return 1.0


def _redraw():
    for w in bpy.context.window_manager.windows:
        for a in w.screen.areas:
            if a.type == 'VIEW_3D':
                a.tag_redraw()


@persistent
def _on_depsgraph(_scene, depsgraph):
    if session is not None and session.sid and not session.applying:
        session.note(depsgraph)


@persistent
def _on_frame(_scene, depsgraph):
    # Un changement de frame a son propre évènement ; en lecture, chaque côté joue sa propre animation.
    if session is not None and session.sid and not session.applying and not _playing():
        session.note(depsgraph)


@persistent
def _on_load(_path):
    _restore()
    if session is None or session.applying:
        return
    if session.server:
        stop()  # Un autre fichier ouvert sur l'iPad : l'ordinateur ne doit pas l'écraser.
    else:
        session.ready = False
        session.sid = ""
        session.resend = True


def start():
    global session
    stop()
    p = bpy.context.window_manager.blender_live
    session = Session(IS_IPAD, p.code, p.host, p.wifi)
    journal("activé ({:s})".format("Wi-Fi autorisé" if p.wifi else "câble"))
    if not bpy.app.timers.is_registered(_timer):
        bpy.app.timers.register(_timer, persistent=True)


def stop():
    global session
    if session is not None:
        session.link.stop()
        session = None


# -----------------------------------------------------------------------------
# Interface.

_restoring = False


def _store(self, _context):
    if not _restoring:
        config_write(code=self.code, host=self.host, wifi=self.wifi)


class LiveProperties(bpy.types.PropertyGroup):
    code: bpy.props.StringProperty(name="Code", description="Le code affiché par Blender sur l'iPad", update=_store)
    host: bpy.props.StringProperty(name="Adresse Wi-Fi", update=_store,
                                   description="Laissez vide pour passer par le câble USB")
    wifi: bpy.props.BoolProperty(name="Autoriser le Wi-Fi", update=_store,
                                 description="Sinon, seul le câble USB est accepté")


class LIVE_OT_start(bpy.types.Operator):
    """Relier Blender sur l'ordinateur et Blender sur l'iPad"""
    bl_idname = "live.start"
    bl_label = "Se connecter"

    def execute(self, context):
        if len(net.clean_code(context.window_manager.blender_live.code)) != 12:
            self.report({'ERROR'}, "Entrez le code de 12 signes affiché par Blender sur l'iPad")
            return {'CANCELLED'}
        start()
        return {'FINISHED'}


class LIVE_OT_stop(bpy.types.Operator):
    """Couper la liaison ; chaque côté garde sa scène"""
    bl_idname = "live.stop"
    bl_label = "Arrêter"

    def execute(self, _context):
        stop()
        return {'FINISHED'}


class LIVE_OT_new_code(bpy.types.Operator):
    """Changer le code : l'ordinateur devra entrer le nouveau"""
    bl_idname = "live.new_code"
    bl_label = "Nouveau code"

    def execute(self, context):
        context.window_manager.blender_live.code = net.new_code()
        if session is not None:
            start()
        return {'FINISHED'}


class LIVE_OT_resend(bpy.types.Operator):
    """Renvoyer toute la scène de l'ordinateur ; elle remplace celle de l'iPad"""
    bl_idname = "live.resend"
    bl_label = "Renvoyer toute la scène"

    @classmethod
    def poll(cls, _context):
        return session is not None and session.ready and not session.server

    def execute(self, _context):
        session.send_scene()
        return {'FINISHED'}


class VIEW3D_PT_blender_live(bpy.types.Panel):
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Live"
    bl_label = "Blender Live"

    def draw(self, context):
        layout = self.layout
        p = context.window_manager.blender_live
        layout.label(text=session.status if session else "Arrêté")
        if IS_IPAD:
            layout.label(text="Code : " + p.code)
            if p.wifi:
                layout.label(text="Adresse : " + (net.local_address() or "pas de Wi-Fi"))
        if session is None:
            if not IS_IPAD:
                layout.prop(p, "code")
                layout.prop(p, "host")
            else:
                layout.prop(p, "wifi")
            layout.operator("live.start", text="Activer" if IS_IPAD else "Se connecter")
        else:
            layout.operator("live.stop")
        if IS_IPAD:
            layout.operator("live.new_code")
        else:
            layout.operator("live.resend")


classes = (LiveProperties, LIVE_OT_start, LIVE_OT_stop, LIVE_OT_new_code, LIVE_OT_resend, VIEW3D_PT_blender_live)


def _restore():
    """Après le démarrage ou l'ouverture d'un fichier : les réglages gardés."""
    global _restoring
    p = bpy.context.window_manager.blender_live
    saved = config_read()
    _restoring = True
    p.host = str(saved.get("host", ""))
    p.wifi = bool(saved.get("wifi", False))
    p.code = str(saved.get("code", ""))
    _restoring = False
    if IS_IPAD and not p.code:
        p.code = net.new_code()


def register():
    for c in classes:
        bpy.utils.register_class(c)
    bpy.types.WindowManager.blender_live = bpy.props.PointerProperty(type=LiveProperties, options={'SKIP_SAVE'})
    bpy.app.handlers.depsgraph_update_post.append(_on_depsgraph)
    bpy.app.handlers.frame_change_post.append(_on_frame)
    bpy.app.handlers.load_post.append(_on_load)
    bpy.app.timers.register(_restore, first_interval=0.0)


def unregister():
    stop()
    if bpy.app.timers.is_registered(_restore):
        bpy.app.timers.unregister(_restore)
    bpy.app.handlers.depsgraph_update_post.remove(_on_depsgraph)
    bpy.app.handlers.frame_change_post.remove(_on_frame)
    bpy.app.handlers.load_post.remove(_on_load)
    del bpy.types.WindowManager.blender_live
    for c in reversed(classes):
        bpy.utils.unregister_class(c)
