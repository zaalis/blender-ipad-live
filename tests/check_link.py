"""Transport seul (Python 3.13) : mauvais code refusé, gros envois intacts, reprise après coupure, tunnel USB simulé."""
import importlib.util, os, pathlib, plistlib, socket, struct, threading, time
spec = importlib.util.spec_from_file_location("link", pathlib.Path(__file__).parent.parent / "blender_live" / "link.py")
net = importlib.util.module_from_spec(spec); spec.loader.exec_module(net)
def wait(f, t=8):
    end = time.time() + t
    while time.time() < end:
        if f(): return True
        time.sleep(0.01)
    return False
with socket.socket() as s: s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]
code = net.new_code(); assert len(net.clean_code(code)) == 12
a = net.Link(True, code, port=port)
bad = net.Link(False, "AAAA-BBBB-CCCC", "127.0.0.1", port=port); time.sleep(2.5)
assert not a.connected and not bad.connected and not a.inbox, "mauvais code accepté"
print("mauvais code :", bad.status); bad.stop()
# Faux service USB d'Apple : liste un iPad, puis relie au port demandé.
usb = socket.create_server(("127.0.0.1", 0))
def mux(c):
    while True:
        try: size = struct.unpack("<4I", net._recv_exact(c, 16))[0]
        except (ConnectionError, OSError): return
        m = plistlib.loads(net._recv_exact(c, size - 16))
        r = {"DeviceList": [{"DeviceID": 7, "Properties": {"ConnectionType": "USB"}}]} if m["MessageType"] == "ListDevices" else {"MessageType": "Result", "Number": 0}
        b = plistlib.dumps(r); c.sendall(struct.pack("<4I", 16 + len(b), 1, 8, 1) + b)
        if m["MessageType"] == "Connect":
            assert m["DeviceID"] == 7 and socket.ntohs(m["PortNumber"]) == port
            d = socket.create_connection(("127.0.0.1", port))
            def cp(x, y):
                try:
                    while (q := x.recv(65536)): y.sendall(q)
                except OSError: pass
                for z in (x, y):
                    try: z.shutdown(socket.SHUT_RDWR)
                    except OSError: pass
            threading.Thread(target=cp, args=(d, c), daemon=True).start(); cp(c, d); return
threading.Thread(target=lambda: [threading.Thread(target=mux, args=(usb.accept()[0],), daemon=True).start() for _ in iter(int, 1)], daemon=True).start()
net.usb_connect.__defaults__ = (usb.getsockname(),)
b = net.Link(False, code.lower().replace("-", " "), port=port)
assert wait(lambda: a.connected and b.connected), (a.status, b.status)
big = os.urandom(60 << 20); t = time.time()
b.send({"t": "x"}, big[:1 << 20], big[1 << 20:]); a.send({"t": "y"}, big); a.send({"t": "vide"})
assert wait(lambda: len(a.inbox) == 1 and len(b.inbox) == 2, 30)
assert a.inbox[0][2] == big and b.inbox[0][2] == big and b.inbox[1][1] == {"t": "vide"} and b.inbox[1][2] == b""
print("2 x 60 Mo chiffrés dans les deux sens : %.2f s" % (time.time() - t))
lat = []
for i in range(50):
    a.inbox.clear(); t = time.perf_counter(); b.send({"i": i}); wait(lambda: a.inbox); lat.append(time.perf_counter() - t)
c0 = time.process_time(); time.sleep(3); print("processeur au repos : %.2f %%" % ((time.process_time() - c0) / 3 * 100))
a.stop(); assert wait(lambda: not b.connected)
a = net.Link(True, code, port=port); assert wait(lambda: a.connected and b.connected), "pas de reprise"
print("reprise ok"); a.stop(); b.stop()
