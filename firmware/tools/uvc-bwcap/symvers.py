#!/usr/bin/env python3
"""Symbol versions for building uvcvideo.ko out of tree, without a full
kernel build: the CRCs come from the stock uvcvideo.ko's __versions table
(every symbol it imports), and each symbol's owner from the __ksymtab_strings
of the modules in its depends= list (else vmlinux).

    symvers.py <stock uvcvideo.ko> <modules dir> <out Module.symvers>
    symvers.py --check <stock uvcvideo.ko> <built uvcvideo.ko>
"""
import glob
import lzma
import os
import struct
import sys


def load(path):
    data = open(path, "rb").read()
    return lzma.decompress(data) if path.endswith(".xz") else data


def sections(d):
    shoff, = struct.unpack_from("<Q", d, 0x28)
    entsize, num, strndx = struct.unpack_from("<HHH", d, 0x3A)
    secs = [struct.unpack_from("<IIQQQQIIQQ", d, shoff + i * entsize) for i in range(num)]
    stroff = secs[strndx][4]
    return {d[stroff + s[0]:d.index(b"\0", stroff + s[0])].decode(): d[s[4]:s[4] + s[5]] for s in secs}


def versions(d):
    v = sections(d)["__versions"]
    return {v[o + 8:o + 64].split(b"\0")[0].decode(): struct.unpack_from("<Q", v, o)[0]
            for o in range(0, len(v), 64)}


def modinfo(d, key):
    for item in sections(d).get(".modinfo", b"").split(b"\0"):
        if item.startswith(key.encode() + b"="):
            return item.split(b"=", 1)[1].decode()
    return ""


def main():
    if sys.argv[1] == "--check":
        stock, built = load(sys.argv[2]), load(sys.argv[3])
        a, b = versions(stock), versions(built)
        bad = [s for s in b if a.get(s) != b[s]]
        vm = (modinfo(stock, "vermagic"), modinfo(built, "vermagic"))
        print(f"imported symbols {len(b)} (stock {len(a)}), not matching stock: {bad or 'none'}")
        print(f"vermagic {vm[1]!r}" + ("" if vm[0] == vm[1] else f" != stock {vm[0]!r}"))
        sys.exit(1 if bad or vm[0] != vm[1] else 0)
    stock, moddir, out = sys.argv[1:4]
    d = load(stock)
    owners = {}
    for dep in filter(None, modinfo(d, "depends").split(",")):
        for pat in {dep, dep.replace("_", "-"), dep.replace("-", "_")}:
            files = glob.glob(f"{moddir}/**/{pat}.ko*", recursive=True)
            if files:
                strings = sections(load(files[0])).get("__ksymtab_strings", b"")
                for sym in strings.split(b"\0"):
                    owners.setdefault(sym.decode(), dep.replace("-", "_"))
                break
    rows = [f"0x{crc:08x}\t{sym}\t{owners.get(sym, 'vmlinux')}\tEXPORT_SYMBOL\t"
            for sym, crc in versions(d).items()]
    open(out, "w").write("\n".join(rows) + "\n")
    print(f"{len(rows)} symbols, owners: {', '.join(sorted({r.split(chr(9))[2] for r in rows}))}")


if __name__ == "__main__":
    main()
