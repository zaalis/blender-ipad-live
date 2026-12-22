# SPDX-License-Identifier: GPL-3.0-or-later
"""Transport de Blender Live : un canal TLS entre Blender sur l'ordinateur et Blender sur l'iPad.

L'iPad écoute, l'ordinateur appelle, par le câble (service USB d'Apple, comme le tunnel de
Vision-Pro) ou par une adresse Wi-Fi. Les deux côtés prouvent qu'ils connaissent le même code
(TLS-PSK avec clé éphémère) : sans lui, rien n'est lu ni accepté.

Ce module ne touche jamais à `bpy` : tout s'y passe dans un fil à part.
"""

import collections
import hashlib
import json
import plistlib
import secrets
import select
import socket
import ssl
import struct
import threading
import time

PORT = 47820
APPLE_USB = ("127.0.0.1", 27015)
CIPHER = "ECDHE-PSK-CHACHA20-POLY1305"
IDENTITY = "blender-live-1"
FRAME = struct.Struct("<IQ")
MAX_HEADER = 64 << 20
MAX_PAYLOAD = 2 << 30
CHUNK = 256 << 10
ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 32 signes, sans I, O, 0 ni 1.


def new_code():
    raw = "".join(secrets.choice(ALPHABET) for _ in range(12))
    return "-".join((raw[:4], raw[4:8], raw[8:]))


def clean_code(code):
    return "".join(c for c in code.upper() if c in ALPHABET)


def derive_key(code):
    return hashlib.scrypt(clean_code(code).encode(), salt=b"blender-live-1", n=1 << 14, r=8, p=1, dklen=32)


def _context(server, key):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER if server else ssl.PROTOCOL_TLS_CLIENT)
    if not server:
        ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE  # Pas de certificat : c'est la clé partagée qui authentifie.
    ctx.minimum_version = ctx.maximum_version = ssl.TLSVersion.TLSv1_2
    ctx.set_ciphers(CIPHER)
    if server:
        ctx.set_psk_server_callback(lambda identity: key if identity == IDENTITY else b"", IDENTITY)
    else:
        ctx.set_psk_client_callback(lambda _hint: (IDENTITY, key))
    return ctx


# -----------------------------------------------------------------------------
# Câble : le service USB d'Apple (« Appareils Apple » ou iTunes) sur l'ordinateur.

def _recv_exact(sock, size):
    data = bytearray()
    while len(data) < size:
        part = sock.recv(size - len(data))
        if not part:
            raise ConnectionError("service USB fermé")
        data += part
    return bytes(data)


def _usb_request(sock, message, **fields):
    body = plistlib.dumps({
        "MessageType": message, "ProgName": "Blender Live", "ClientVersionString": "1",
        "kLibUSBMuxVersion": 3, **fields,
    })
    sock.sendall(struct.pack("<4I", 16 + len(body), 1, 8, 1) + body)
    size = struct.unpack("<4I", _recv_exact(sock, 16))[0]
    if not 16 < size <= 1 << 20:
        raise ConnectionError("réponse USB invalide")
    return plistlib.loads(_recv_exact(sock, size - 16))


def usb_connect(port, address=APPLE_USB):
    """Ouvre un flux vers `port` sur le premier iPad branché dont l'app écoute."""
    try:
        with socket.create_connection(address, 3) as sock:
            devices = _usb_request(sock, "ListDevices").get("DeviceList", [])
    except OSError as ex:
        raise ConnectionError("Service USB d'Apple absent (installez « Appareils Apple »)") from ex
    ids = [d["DeviceID"] for d in devices if d.get("Properties", {}).get("ConnectionType") == "USB"]
    if not ids:
        raise ConnectionError("Aucun iPad branché en USB")
    for device in ids:
        sock = socket.create_connection(address, 3)
        try:
            # Le port est attendu dans l'ordre des octets du réseau.
            if _usb_request(sock, "Connect", DeviceID=device, PortNumber=socket.htons(port)).get("Number") == 0:
                return sock
        except (OSError, ValueError):
            pass
        sock.close()
    raise ConnectionError("iPad branché : activez Live dans Blender sur l'iPad")


def local_address():
    """L'adresse Wi-Fi de cette machine (aucun paquet n'est envoyé)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        try:
            sock.connect(("192.0.2.1", 9))
            return sock.getsockname()[0]
        except OSError:
            return ""


# -----------------------------------------------------------------------------

class Link:
    """Un canal qui se rétablit tout seul. `inbox` et `status` se lisent depuis le fil principal."""

    def __init__(self, server, code, host="", wifi=False, port=PORT):
        self.server, self.host, self.wifi, self.port = server, host.strip(), wifi, port
        self.status = "Démarrage…"
        self.epoch = 0  # Change à chaque connexion établie.
        self.connected = False
        self.inbox = collections.deque()  # (epoch, en-tête, contenu)
        self.received = self.sent = 0
        self._code = code
        self._out = collections.deque()
        self._out_bytes = 0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._wake_r, self._wake_w = socket.socketpair()
        self._wake_r.setblocking(False)
        self._wake_w.setblocking(False)
        self._thread = threading.Thread(target=self._run, name="blender-live", daemon=True)
        self._thread.start()

    # Fil principal.

    @property
    def pending(self):
        """Octets en attente d'envoi : au-delà d'un seuil, l'appelant patiente."""
        return self._out_bytes

    def send(self, header, *buffers):
        head = json.dumps(header, separators=(",", ":")).encode()
        size = sum(len(b) for b in buffers)
        with self._lock:
            if not self.connected:
                return False
            self._out.append(memoryview(FRAME.pack(len(head), size) + head))
            self._out.extend(memoryview(b) for b in buffers if len(b))
            self._out_bytes += FRAME.size + len(head) + size
        self._wake()
        return True

    def stop(self):
        self._stop.set()
        self._wake()
        self._thread.join(2.0)

    # Fil du réseau.

    def _wake(self):
        try:
            self._wake_w.send(b"x")
        except OSError:
            pass  # Déjà réveillé.

    def _run(self):
        try:
            ctx = _context(self.server, derive_key(self._code))
        except Exception as ex:
            self.status = f"TLS indisponible : {ex}"
            return
        while not self._stop.is_set():
            try:
                if self.server:
                    self._serve(ctx)
                else:
                    self._dial(ctx)
            except (OSError, ConnectionError, ValueError) as ex:
                self.status = self._explain(ex)
            self._stop.wait(1.5)
        self._wake_r.close()
        self._wake_w.close()

    @staticmethod
    def _explain(ex):
        if isinstance(ex, ssl.SSLError):
            return "Code refusé : vérifiez le code affiché sur l'iPad"
        if isinstance(ex, TimeoutError):
            return "Pas de réponse"
        return str(ex) or type(ex).__name__

    def _dial(self, ctx):
        sock = socket.create_connection((self.host, self.port), 4) if self.host else usb_connect(self.port)
        self._session(ctx, sock)

    def _serve(self, ctx):
        # iPadOS peut fermer l'écoute quand l'app passe en arrière-plan : elle est refaite.
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        with listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            listener.bind(("0.0.0.0" if self.wifi else "127.0.0.1", self.port))
            listener.listen(2)
            while not self._stop.is_set():
                self.status = "En attente de l'ordinateur"
                ready, _, _ = select.select([listener, self._wake_r], [], [])
                self._drain_wake()
                if listener not in ready:
                    continue
                sock, _peer = listener.accept()
                try:
                    self._session(ctx, sock)
                except (OSError, ConnectionError, ValueError) as ex:
                    self.status = self._explain(ex)
                    self._stop.wait(1.0)

    def _drain_wake(self):
        try:
            while self._wake_r.recv(4096):
                pass
        except OSError:
            pass

    def _session(self, ctx, raw):
        with raw:
            raw.settimeout(6)
            raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with ctx.wrap_socket(raw, server_side=self.server) as sock:
                sock.setblocking(False)
                with self._lock:
                    self._out.clear()
                    self._out_bytes = 0
                    self.epoch += 1
                    self.connected = True
                self.status = "Connecté"
                try:
                    self._pump(sock)
                finally:
                    with self._lock:
                        self.connected = False
                        self._out.clear()
                        self._out_bytes = 0

    def _pump(self, sock):
        need, stage, header = FRAME.size, 0, None
        size = 0
        buf, filled = bytearray(need), 0
        want_write_to_read = False
        heard = said = time.monotonic()
        while not self._stop.is_set():
            writing = bool(self._out) or want_write_to_read
            timeout = 0 if sock.pending() else 3.0
            readable, writable, _ = select.select([sock, self._wake_r], [sock] if writing else [], [], timeout)
            if self._wake_r in readable:
                self._drain_wake()
            now = time.monotonic()

            if writable:
                want_write_to_read = False
                budget = 4 << 20
                while self._out and budget > 0:
                    part = self._out[0]
                    try:
                        n = sock.send(part[:CHUNK])
                    except (ssl.SSLWantWriteError, ssl.SSLWantReadError):
                        break
                    said = now
                    budget -= n
                    self.sent += n
                    with self._lock:
                        self._out_bytes -= n
                        if n == len(part):
                            self._out.popleft()
                        else:
                            self._out[0] = part[n:]
            elif not self._out and now - said > 5.0:
                # Signe de vie : un câble retiré ne ferme pas toujours la connexion.
                with self._lock:
                    beat = FRAME.pack(2, 0) + b"{}"
                    self._out.append(memoryview(beat))
                    self._out_bytes += len(beat)
                said = now

            if sock in readable or sock.pending():
                budget = 8 << 20
                while budget > 0:
                    try:
                        n = sock.recv_into(memoryview(buf)[filled:], need - filled)
                    except ssl.SSLWantReadError:
                        break
                    except ssl.SSLWantWriteError:
                        want_write_to_read = True
                        break
                    if n == 0:
                        raise ConnectionError("Connexion fermée")
                    heard = now
                    self.received += n
                    budget -= n
                    filled += n
                    if filled < need:
                        continue
                    if stage == 0:
                        head, size = FRAME.unpack(buf)
                        if not 0 < head <= MAX_HEADER or size > MAX_PAYLOAD:
                            raise ConnectionError("Message invalide")
                        stage, need = 1, head
                    elif stage == 1:
                        header = json.loads(bytes(buf))
                        if not isinstance(header, dict):
                            raise ConnectionError("Message invalide")
                        stage, need = 2, size
                    else:
                        self._deliver(header, buf)
                        stage, need = 0, FRAME.size
                    if need == 0:  # Un message sans contenu.
                        self._deliver(header, b"")
                        stage, need = 0, FRAME.size
                    buf, filled = bytearray(need), 0
            if now - heard > 20.0:
                raise ConnectionError("L'autre côté ne répond plus")

    def _deliver(self, header, payload):
        if header:
            self.inbox.append((self.epoch, header, payload))
