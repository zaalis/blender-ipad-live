"""Refuse une app iPad qui contient des instructions que la puce M3 n'a pas.

Compiler pour « apple-m5 » produit des instructions CSSC (abs, ctz, smax…) : sur un iPad M3,
l'app meurt au lancement avec « Illegal instruction ». Usage : python check_cpu.py <exécutable>
"""
import array
import struct
import sys


def text_section(data):
    magic, = struct.unpack_from("<I", data, 0)
    if magic != 0xFEEDFACF:
        sys.exit("Ce n'est pas un exécutable Mach-O 64 bits")
    ncmds, = struct.unpack_from("<I", data, 16)
    pos = 32
    for _ in range(ncmds):
        cmd, size = struct.unpack_from("<II", data, pos)
        if cmd == 0x19:  # LC_SEGMENT_64
            nsects, = struct.unpack_from("<I", data, pos + 64)
            for i in range(nsects):
                s = pos + 72 + i * 80
                name, segment = data[s:s + 16].rstrip(b"\0"), data[s + 16:s + 32].rstrip(b"\0")
                if (segment, name) == (b"__TEXT", b"__text"):
                    length, = struct.unpack_from("<Q", data, s + 40)
                    offset, = struct.unpack_from("<I", data, s + 48)
                    return data[offset:offset + length]
        pos += size
    sys.exit("Section __text introuvable")


with open(sys.argv[1], "rb") as fh:
    code = array.array("I", text_section(fh.read()))
# smax, smin, umax, umin entre registres : la forme la plus courante des instructions CSSC.
found = sum(1 for w in code if w & 0x7FE0F000 == 0x1AC06000)
print(f"{len(code)} instructions, dont {found} CSSC")
if found:
    sys.exit("ECHEC : cette app planterait au lancement sur un iPad M3")
