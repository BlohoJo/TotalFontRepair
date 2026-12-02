"""Windows .fon (MZ/NE) and bare .fnt repair.

A .fon file is a 16-bit NE executable whose resource table carries FONTDIR
(0x8007) and FONT (0x8008) resources.  We parse the NE header, validate each
FNT resource, drop the ones that are unusable and rebuild a clean NE container
with a regenerated FONTDIR.  Metrics inside valid FNT resources are kept
byte-for-byte.
"""
import struct


class FonError(Exception):
    pass


def _u16(d, o):
    return struct.unpack_from("<H", d, o)[0]


def _u32(d, o):
    return struct.unpack_from("<I", d, o)[0]


def fnt_info(fnt):
    """Validate an FNT resource. Returns (ok, info_dict, problems)."""
    probs = []
    info = {}
    if len(fnt) < 118:
        return False, info, ["FNT shorter than header (%d bytes)" % len(fnt)]
    ver = _u16(fnt, 0)
    size = _u32(fnt, 2)
    info["version"] = ver
    info["size"] = size
    if ver not in (0x100, 0x200, 0x300):
        probs.append("bad FNT version 0x%x" % ver)
        return False, info, probs
    hdr = 118 if ver >= 0x300 else 0x76
    if ver == 0x100:
        hdr = 0x75
    if size > len(fnt):
        probs.append("dfSize %d > resource length %d (truncated)" % (size, len(fnt)))
    ftype = _u16(fnt, 0x42)
    points = _u16(fnt, 0x44)
    pix_h = _u16(fnt, 0x58)
    first = fnt[0x5F]
    last = fnt[0x60]
    face_off = _u32(fnt, 0x69)
    info.update(type=ftype, points=points, pix_height=pix_h, first=first, last=last, face_off=face_off)
    if last < first:
        probs.append("dfLastChar < dfFirstChar")
    if pix_h == 0:
        probs.append("dfPixHeight is 0")
    if points == 0:
        probs.append("dfPoints is 0")
    nchars = last - first + 2
    entry = 4 if ver == 0x200 else 6
    if ver == 0x100:
        entry = 2
    ctab = hdr
    if ctab + nchars * entry > len(fnt):
        probs.append("character table runs past end of resource")
    if not (ftype & 1):
        # raster: bitmap offsets must lie inside the resource
        bad = 0
        for i in range(nchars):
            o = ctab + i * entry
            if o + entry > len(fnt):
                break
            if ver == 0x200:
                w, off = struct.unpack_from("<HH", fnt, o)
            elif ver == 0x300:
                w, off = struct.unpack_from("<HI", fnt, o)
            else:
                continue
            rows = pix_h
            cols = (w + 7) // 8
            if w and (off < hdr or off + rows * cols > len(fnt)):
                bad += 1
        info["bad_glyphs"] = bad
        info["nchars"] = nchars
        if bad:
            probs.append("%d glyph bitmaps point outside the resource" % bad)
            if bad > nchars // 2:
                probs.append("most glyph bitmaps unusable")
    if face_off and face_off < len(fnt):
        end = fnt.find(b"\0", face_off)
        name = fnt[face_off:end if end > 0 else face_off + 32]
        info["face"] = name.decode("latin-1", "replace")
    else:
        probs.append("dfFace offset outside resource")
    fatal = [p for p in probs if "truncated" in p or "past end" in p or "most glyph" in p or "dfLastChar" in p or "outside resource" in p and "dfFace" not in p]
    return not fatal, info, probs


def _fix_fnt(fnt, info, probs):
    """Fix soft problems in an FNT (face name offset, dfSize, zero points)."""
    b = bytearray(fnt)
    size = _u32(b, 2)
    if size != len(b):
        struct.pack_into("<I", b, 2, len(b))
    if "dfFace offset outside resource" in probs:
        # point dfFace at a name appended to the end of the resource
        name = b"Font\0"
        struct.pack_into("<I", b, 0x69, len(b))
        b += name
        struct.pack_into("<I", b, 2, len(b))
    if info.get("bad_glyphs"):
        # blank glyphs whose bitmap lies outside the resource (width 0, valid offset)
        ver = info["version"]
        hdr = 118 if ver >= 0x300 else 0x76
        entry = 4 if ver == 0x200 else 6
        pix_h = info["pix_height"]
        for i in range(info["nchars"]):
            o = hdr + i * entry
            if o + entry > len(b):
                break
            if ver == 0x200:
                w, off = struct.unpack_from("<HH", b, o)
            else:
                w, off = struct.unpack_from("<HI", b, o)
            if w and (off < hdr or off + pix_h * ((w + 7) // 8) > len(b)):
                if ver == 0x200:
                    struct.pack_into("<HH", b, o, 0, hdr + info["nchars"] * entry)
                else:
                    struct.pack_into("<HI", b, o, 0, hdr + info["nchars"] * entry)
    if info.get("points") == 0 and info.get("pix_height"):
        vres = _u16(b, 0x48) or 96
        struct.pack_into("<H", b, 0x44, max(1, int(round(info["pix_height"] * 72.0 / vres))))
    return bytes(b)


def parse_fon(data):
    """Return (fnt_list, notes). fnt_list = [(resource_id, bytes)]."""
    notes = []
    if len(data) < 64 or data[:2] != b"MZ":
        raise FonError("not an MZ executable")
    ne_off = _u32(data, 0x3C)
    if ne_off + 64 > len(data) or data[ne_off:ne_off + 2] != b"NE":
        # scan for NE header
        idx = data.find(b"NE", 0x40)
        found = False
        while idx != -1 and idx + 64 <= len(data):
            if _u16(data, idx + 0x24) and _u16(data, idx + 0x24) < 0x4000:
                ne_off = idx
                found = True
                notes.append("NE header offset in MZ header was wrong - located by scan")
                break
            idx = data.find(b"NE", idx + 1)
        if not found:
            raise FonError("no NE header found")
    res_tab = ne_off + _u16(data, ne_off + 0x24)
    if res_tab >= len(data):
        raise FonError("resource table offset outside file")
    shift = _u16(data, res_tab)
    if shift > 16:
        notes.append("bad alignment shift %d - assuming 4" % shift)
        shift = 4
    pos = res_tab + 2
    fnts = []
    while pos + 8 <= len(data):
        tid = _u16(data, pos)
        if tid == 0:
            break
        cnt = _u16(data, pos + 2)
        pos += 8
        for i in range(cnt):
            if pos + 12 > len(data):
                break
            off = _u16(data, pos) << shift
            ln = _u16(data, pos + 2) << shift
            rid = _u16(data, pos + 6)
            pos += 12
            if tid == 0x8008:
                if off >= len(data) or ln == 0:
                    notes.append("FONT resource %d points outside file" % (rid & 0x7FFF))
                    continue
                fnts.append((rid & 0x7FFF, data[off:off + ln]))
    if not fnts:
        # last resort: scan for FNT headers by version word + size
        for ver in (b"\x00\x02", b"\x00\x03"):
            idx = data.find(ver)
            while idx != -1:
                if idx + 6 <= len(data):
                    size = _u32(data, idx + 2)
                    if 118 < size <= len(data) - idx:
                        fnts.append((len(fnts) + 1, data[idx:idx + size]))
                        notes.append("FONT resource recovered by scanning at offset %d" % idx)
                idx = data.find(ver, idx + 1)
    return fnts, notes


def _fontdir(fnts):
    out = struct.pack("<H", len(fnts))
    for rid, fnt in fnts:
        face_off = _u32(fnt, 0x69)
        end = fnt.find(b"\0", face_off)
        face = fnt[face_off:end] if 0 < end else b"Font"
        dev_off = _u32(fnt, 0x65)
        dev = b""
        if dev_off and dev_off < len(fnt):
            e = fnt.find(b"\0", dev_off)
            dev = fnt[dev_off:e] if e > 0 else b""
        out += struct.pack("<H", rid) + fnt[:0x71] + dev + b"\0" + face + b"\0"
    return out


def build_fon(fnts, module_name=b"FONTRES", description=b"Repaired font"):
    """Build a minimal, valid NE .fon around the given FNT resources."""
    shift = 4
    align = 1 << shift
    stub = bytearray(64)
    stub[:2] = b"MZ"
    struct.pack_into("<H", stub, 2, 64 % 512)
    struct.pack_into("<H", stub, 4, 1)
    struct.pack_into("<H", stub, 8, 4)
    struct.pack_into("<H", stub, 0x18, 0x40)
    struct.pack_into("<I", stub, 0x3C, 64)
    # NE header (64 bytes) + resource table + resident names + nonres names
    res_entries = 1 + len(fnts)
    type_ids = [(0x8007, 1), (0x8008, len(fnts))]
    rt_len = 2 + sum(8 + 12 * n for _, n in type_ids) + 2
    # resource names: "FONTDIR" as string name for the FONTDIR resource is conventional
    names = b"\x07FONTDIR"
    rt_len += len(names) + 1
    resident = struct.pack("B", len(module_name)) + module_name + b"\0\0" + b"\0"
    nonres = struct.pack("B", len(description)) + description + b"\0\0" + b"\0"
    ne_off = 64
    rt_off = 64
    rn_off = rt_off + rt_len
    nr_off = ne_off + rn_off + len(resident)
    hdr_total = ne_off + rn_off + len(resident) + len(nonres)
    data_start = (hdr_total + align - 1) // align * align
    # lay out resources
    blobs = []
    cur = data_start
    fd = _fontdir(fnts)
    for blob in [fd] + [f for _, f in fnts]:
        off = cur
        ln = (len(blob) + align - 1) // align * align
        blobs.append((off, ln, blob))
        cur += ln
    ne = bytearray(64)
    ne[:2] = b"NE"
    ne[2] = 5
    ne[3] = 1
    struct.pack_into("<H", ne, 0x0C, 0x8300)  # flags: library, no data
    struct.pack_into("<H", ne, 0x22, rt_off)  # segment table (empty) -> same as resource table
    struct.pack_into("<H", ne, 0x24, rt_off)
    struct.pack_into("<H", ne, 0x26, rn_off)
    struct.pack_into("<H", ne, 0x28, rn_off)  # module reference table (empty)
    struct.pack_into("<H", ne, 0x2A, rn_off)  # imported names (empty)
    struct.pack_into("<I", ne, 0x2C, nr_off)
    struct.pack_into("<H", ne, 0x30, len(nonres))
    struct.pack_into("<H", ne, 0x32, shift)
    struct.pack_into("<H", ne, 0x34, len(fnts) + 1)
    ne[0x36] = 2  # target OS: Windows
    rt = struct.pack("<H", shift)
    name_off = rt_len - len(names) - 1 - 2 + 0  # offset of names within resource table
    name_off = 2 + sum(8 + 12 * n for _, n in type_ids) + 2
    # FONTDIR
    off, ln, blob = blobs[0]
    rt += struct.pack("<HHI", 0x8007, 1, 0)
    rt += struct.pack("<HHHHHH", off >> shift, ln >> shift, 0x0C30, 0x8001 if False else 0, 0, 0)
    # fix FONTDIR id to name offset
    rt = rt[:-12] + struct.pack("<HHHHHH", off >> shift, ln >> shift, 0x0C30, name_off, 0, 0)
    rt += struct.pack("<HHI", 0x8008, len(fnts), 0)
    for (rid, _), (off, ln, blob) in zip(fnts, blobs[1:]):
        rt += struct.pack("<HHHHHH", off >> shift, ln >> shift, 0x1C30, 0x8000 | rid, 0, 0)
    rt += b"\0\0" + names + b"\0"
    assert len(rt) == rt_len, (len(rt), rt_len)
    out = bytearray(bytes(stub) + bytes(ne) + rt + resident + nonres)
    out += b"\0" * (data_start - len(out))
    for off, ln, blob in blobs:
        assert len(out) == off
        out += blob + b"\0" * (ln - len(blob))
    return bytes(out)


def repair_fon(data, log, filename_hint="font"):
    """Repair a .fon or bare .fnt. Returns (bytes, total_fnts, kept_fnts, changed)."""
    is_fnt = data[:2] in (b"\x00\x02", b"\x00\x03") and data[:2] != b"MZ"
    if is_fnt:
        fnts = [(1, data)]
        notes = ["bare FNT resource"]
    else:
        fnts, notes = parse_fon(data)
    for n in notes:
        log.add(n)
    total = len(fnts) + sum(1 for n in notes if 'points outside file' in n)
    kept = []
    for rid, fnt in fnts:
        ok, info, probs = fnt_info(fnt)
        if not ok:
            log.add("FONT resource %d dropped: %s" % (rid, "; ".join(probs)))
            continue
        if probs:
            log.add("FONT resource %d fixed: %s" % (rid, "; ".join(probs)))
            fnt = _fix_fnt(fnt, info, probs)
        log.glyphs_total += info.get("nchars", 0)
        log.glyphs_lost += info.get("bad_glyphs", 0)
        kept.append((rid, fnt))
    if not kept:
        raise FonError("no usable FONT resources (%d listed)" % total)
    if is_fnt:
        out = kept[0][1]
        return out, total, len(kept), out != data
    face = b"FONTRES"
    try:
        f = kept[0][1]
        fo = _u32(f, 0x69)
        e = f.find(b"\0", fo)
        if e > fo:
            face = f[fo:e][:60]
    except Exception:
        pass
    out = build_fon(kept, module_name=b"FONTRES", description=b"FONTRES 100,96,96 : " + face)
    changed = out != data
    if changed:
        log.add("NE container rebuilt with %d of %d FONT resources" % (len(kept), total))
    return out, total, len(kept), changed


def validate_fon(data):
    """Return list of problems (empty = ok)."""
    try:
        if data[:2] == b"MZ":
            fnts, notes = parse_fon(data)
        else:
            fnts, notes = [(1, data)], []
    except FonError as e:
        return [str(e)]
    probs = list(notes)
    if not fnts:
        probs.append("no FONT resources")
    for rid, f in fnts:
        ok, info, p = fnt_info(f)
        if not ok:
            probs.append("FONT %d: %s" % (rid, "; ".join(p)))
    return probs
