"""Relie deux Blender sur cette machine et compare leurs scènes : python run_live.py <blender.exe>"""
import json, pathlib, socket, subprocess, sys, tempfile
here = pathlib.Path(__file__).parent
with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]
    procs = [subprocess.Popen([sys.argv[1], "-b", "--factory-startup", "-P", str(here / "live_peer.py"), "--", r, tmp, str(port)],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT) for r in ("ipad", "pc")]
    logs = []
    for p in procs:
        try: logs.append(p.communicate(timeout=170)[0].decode(errors="replace"))
        except subprocess.TimeoutExpired: p.kill(); logs.append(p.communicate()[0].decode(errors="replace") + "\nTIMEOUT")

    def diff(a, b, path=""):
        if isinstance(a, dict) and isinstance(b, dict):
            for k in sorted(a.keys() | b.keys()):
                yield from diff(a.get(k, "<absent>"), b.get(k, "<absent>"), f"{path}/{k}")
        elif isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
            for i, (x, y) in enumerate(zip(a, b)): yield from diff(x, y, f"{path}[{i}]")
        elif a != b and not (isinstance(a, float) and isinstance(b, float) and abs(a - b) < 1e-6): yield f"{path}: pc={str(a)[:90]} ipad={str(b)[:90]}"

    bad = 0
    names = sorted({f.name.split(".")[1] for f in pathlib.Path(tmp).glob("*.at")})
    for n in names:
        try: a, b = (json.load(open(f"{tmp}/{r}.{n}.json")) for r in ("pc", "ipad"))
        except FileNotFoundError: print("ABSENT ", n); bad += 1; continue
        d = list(diff(a["state"], b["state"]))
        ok = not d and not a["error"] and not b["error"] and not a["echo"] and not b["echo"]
        bad += not ok
        print("ok     " if ok else "ECHEC  ", n, "" if ok else f"echo={a['echo']},{b['echo']} err={a['error']!r},{b['error']!r}")
        for x in d[:8]: print("        ", x)
    if bad or len(names) < 17 or any("PEER-OK" not in l for l in logs):
        for l in logs: print("-----\n" + l[-3500:])
        sys.exit(1)
    print([l.split("PEER-OK")[1].strip().splitlines()[0] for l in logs])
