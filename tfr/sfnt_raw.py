"""
Low-level ("raw") sfnt handling that does NOT depend on fontTools being able to
parse the font.  Works directly on bytes:

  * parse the table directory (tolerant),
  * recover a lost / corrupt table directory by scanning for the directory itself
    or for table signatures,
  * split / join TrueType & OpenType collections,
  * rebuild a byte-exact-as-possible sfnt with correct alignment, padding,
    sorted directory, searchRange/entrySelector/rangeShift, table checksums
    and head.checkSumAdjustment.

Everything here only moves bytes around; the per-table *content* repairs live in
sfnt_tables.py.
"""
import math
import re
import struct

SFNT_TT = b"\x00\x01\x00\x00"
SFNT_OTTO = b"OTTO"
SFNT_TRUE = b"true"
SFNT_TYP1 = b"typ1"
SFNT_TTCF = b"ttcf"
VALID_SFNT_VERSIONS = (SFNT_TT, SFNT_OTTO, SFNT_TRUE)

# Tags that are known to exist in real-world fonts.  Used for directory scanning.
KNOWN_TAGS = {
    b"BASE", b"CBDT", b"CBLC", b"CFF ", b"CFF2", b"COLR", b"CPAL", b"DSIG", b"EBDT",
    b"EBLC", b"EBSC", b"FFTM", b"GDEF", b"GPOS", b"GSUB", b"HVAR", b"JSTF", b"LTSH",
    b"MATH", b"MERG", b"MVAR", b"OS/2", b"PCLT", b"PfEd", b"STAT", b"SVG ", b"TSI0",
    b"TSI1", b"TSI2", b"TSI3", b"TSI5", b"TTFA", b"VDMX", b"VORG", b"VVAR", b"Zapf",
    b"acnt", b"ankr", b"avar", b"bdat", b"bhed", b"bloc", b"bsln", b"cmap", b"cvar",
    b"cvt ", b"fdsc", b"feat", b"fmtx", b"fond", b"fpgm", b"fvar", b"gasp", b"gcid",
    b"glyf", b"gvar", b"hdmx", b"head", b"hhea", b"hmtx", b"hsty", b"just", b"kern",
    b"kerx", b"lcar", b"loca", b"ltag", b"maxp", b"meta", b"mort", b"morx", b"name",
    b"opbd", b"post", b"prep", b"prop", b"sbix", b"trak", b"vhea", b"vmtx", b"webf",
    b"xref", b"Silf", b"Glat", b"Gloc", b"Feat", b"Sill",
}

REQUIRED_TT = ["cmap", "head", "hhea", "hmtx", "maxp", "name", "OS/2", "post", "glyf", "loca"]
REQUIRED_CFF = ["cmap", "head", "hhea", "hmtx", "maxp", "name", "OS/2", "post", "CFF "]


class SfntError(Exception):
    pass


def calc_checksum(data):
    """OpenType table checksum (sum of big-endian uint32, zero padded)."""
    if len(data) % 4:
        data = data + b"\0" * (4 - len(data) % 4)
    n = len(data) // 4
    return sum(struct.unpack(">%dL" % n, data)) & 0xFFFFFFFF


def is_plausible_tag(tag):
    """A table tag must be 4 printable ASCII bytes (0x20-0x7E)."""
    return len(tag) == 4 and all(0x20 <= b <= 0x7E for b in tag)


def tag_str(tag):
    return tag.decode("latin-1")


def tag_bytes(tag):
    if isinstance(tag, bytes):
        return tag
    return tag.encode("latin-1")


# --------------------------------------------------------------------------
# Directory parsing
# --------------------------------------------------------------------------
class RawTable(object):
    __slots__ = ("tag", "checksum", "offset", "length", "data", "truncated", "note")

    def __init__(self, tag, checksum, offset, length, data=b"", truncated=False, note=""):
        self.tag = tag
        self.checksum = checksum
        self.offset = offset
        self.length = length
        self.data = data
        self.truncated = truncated
        self.note = note

    def __repr__(self):
        return "<RawTable %s off=%d len=%d%s>" % (self.tag, self.offset, self.length,
                                                  " TRUNC" if self.truncated else "")


class RawSfnt(object):
    """One sfnt font (table collection) held in memory as raw bytes per table."""

    def __init__(self, sfnt_version=SFNT_TT):
        self.sfnt_version = sfnt_version
        self.tables = {}       # tag(str) -> bytes
        self.notes = []        # human readable list of things that were wrong/fixed
        self.original_order = []

    def copy(self):
        n = RawSfnt(self.sfnt_version)
        n.tables = dict(self.tables)
        n.notes = list(self.notes)
        n.original_order = list(self.original_order)
        return n

    def has_cff(self):
        return "CFF " in self.tables or "CFF2" in self.tables

    def has_glyf(self):
        return "glyf" in self.tables

    def missing_required(self):
        req = REQUIRED_CFF if self.has_cff() else REQUIRED_TT
        return [t for t in req if t not in self.tables]

    def build(self):
        return build_sfnt(self.tables, self.sfnt_version)


def parse_directory(data, base=0, filesize=None, strict=False):
    """
    Parse the table directory that starts at `base`.  Returns (sfnt_version,
    list[RawTable], notes).  Tolerant: bad entries are reported, not fatal.
    """
    notes = []
    if filesize is None:
        filesize = len(data)
    if base + 12 > len(data):
        raise SfntError("file too small for an sfnt header")
    sfnt_version = data[base:base + 4]
    num_tables, search_range, entry_selector, range_shift = struct.unpack(">HHHH", data[base + 4:base + 12])
    if num_tables == 0 or num_tables > 512:
        raise SfntError("implausible numTables=%d" % num_tables)
    if num_tables:
        es = int(math.floor(math.log(num_tables, 2)))
        sr = (2 ** es) * 16
        rs = num_tables * 16 - sr
        if (search_range, entry_selector, range_shift) != (sr, es, rs):
            notes.append("searchRange/entrySelector/rangeShift wrong")
    entries = []
    bad = 0
    pos = base + 12
    for i in range(num_tables):
        if pos + 16 > len(data):
            notes.append("table directory truncated at entry %d" % i)
            break
        tag, csum, off, length = struct.unpack(">4sLLL", data[pos:pos + 16])
        pos += 16
        if not is_plausible_tag(tag):
            bad += 1
            notes.append("garbage directory entry %d (tag %r) dropped" % (i, tag))
            continue
        if off >= filesize or off == 0 and length:
            if tag == b"\0\0\0\0" and off == 0 and length == 0:
                continue
            bad += 1
            notes.append("table %s offset %d beyond EOF; dropped" % (tag_str(tag), off))
            continue
        trunc = False
        if off + length > filesize:
            trunc = True
            notes.append("table %s overruns EOF (%d bytes missing) - clamped" % (tag_str(tag), off + length - filesize))
            length = filesize - off
        entries.append(RawTable(tag_str(tag), csum, off, length, data[off:off + length], trunc))
    if strict and bad:
        raise SfntError("bad directory")
    if not entries:
        raise SfntError("no usable table directory entries")
    return sfnt_version, entries, notes


def scan_for_directory(data):
    """
    When the header is damaged, look for the table directory itself: a run of
    16-byte records whose tags are known.  Returns base offset of the sfnt
    header or None.
    """
    best = None
    best_count = 0
    limit = min(len(data), 1 << 20)
    for pos in range(0, limit - 16):
        tag = data[pos:pos + 4]
        if tag not in KNOWN_TAGS:
            continue
        # count consecutive plausible entries
        n = 0
        p = pos
        while p + 16 <= len(data):
            t = data[p:p + 4]
            if not is_plausible_tag(t):
                break
            off, ln = struct.unpack(">LL", data[p + 8:p + 16])
            if off > len(data) or ln > len(data):
                break
            n += 1
            p += 16
        if n >= 3 and n > best_count:
            best_count = n
            best = pos - 12
    if best is not None and best >= 0:
        return best, best_count
    return None, 0


_GLYF_HEAD_RE = re.compile(rb"\x5f\x0f\x3c\xf5")  # head.magicNumber


def scan_for_tables(data):
    """
    Last resort when there is no directory at all: locate tables by content
    signatures.  Only a few tables have detectable signatures; we return what we
    can find.  Lengths are heuristically bounded by the next found table.
    """
    found = {}
    # head: magicNumber at +12
    for m in _GLYF_HEAD_RE.finditer(data):
        start = m.start() - 12
        if start >= 0:
            ver = data[start:start + 4]
            if ver in (b"\x00\x01\x00\x00",):
                found["head"] = (start, 54)
                break
    # OS/2 : version 0..5 followed by plausible xAvgCharWidth/weight/width
    for pos in range(0, max(0, len(data) - 78), 2):
        ver, avg, weight, width = struct.unpack(">HhHH", data[pos:pos + 8])
        if ver <= 5 and 1 <= weight <= 1000 and 1 <= width <= 9 and -4000 < avg < 4000:
            vend = data[pos + 58:pos + 62]
            if is_plausible_tag(vend):
                found["OS/2"] = (pos, {0: 78, 1: 86, 2: 96, 3: 96, 4: 96, 5: 100}[ver])
                break
    # cmap: version 0, numTables small, first record platform 0..4
    for pos in range(0, max(0, len(data) - 12), 2):
        ver, n = struct.unpack(">HH", data[pos:pos + 4])
        if ver == 0 and 1 <= n <= 8:
            pid, eid, off = struct.unpack(">HHL", data[pos + 4:pos + 12])
            if pid <= 4 and eid <= 10 and 12 <= off < len(data) - pos and off == 4 + 8 * n:
                found["cmap"] = (pos, None)
                break
    # name: format 0/1, count, stringOffset == 6 + 12*count
    for pos in range(0, max(0, len(data) - 6), 2):
        fmt, cnt, soff = struct.unpack(">HHH", data[pos:pos + 6])
        if fmt in (0, 1) and 1 <= cnt <= 500 and soff == 6 + 12 * cnt:
            pid = struct.unpack(">H", data[pos + 6:pos + 8])[0]
            if pid <= 4:
                found["name"] = (pos, None)
                break
    # post: version 1/2/2.5/3 then italicAngle...
    for pos in range(0, max(0, len(data) - 32), 2):
        ver = data[pos:pos + 4]
        if ver in (b"\x00\x01\x00\x00", b"\x00\x02\x00\x00", b"\x00\x03\x00\x00", b"\x00\x02\x50\x00"):
            # isFixedPitch must be 0/1
            fixed = struct.unpack(">L", data[pos + 12:pos + 16])[0]
            if fixed in (0, 1) and pos not in (v[0] for v in found.values()):
                found["post"] = (pos, None)
                break
    # maxp: version 0x00005000 or 0x00010000 + numGlyphs
    for pos in range(0, max(0, len(data) - 32), 2):
        ver = data[pos:pos + 4]
        if ver == b"\x00\x01\x00\x00":
            ng, maxpts, maxcont = struct.unpack(">HHH", data[pos + 4:pos + 10])
            if 1 <= ng <= 65535 and maxcont <= 4096 and maxpts <= 20000 and pos != found.get("head", (-1,))[0]:
                found["maxp"] = (pos, 32)
                break
        elif ver == b"\x00\x00\x50\x00":
            found["maxp"] = (pos, 6)
            break
    # hhea: version 1.0, ascent>0, descent<=0, numberOfHMetrics
    for pos in range(0, max(0, len(data) - 36), 2):
        if data[pos:pos + 4] == b"\x00\x01\x00\x00":
            asc, desc = struct.unpack(">hh", data[pos + 4:pos + 8])
            reserved = data[pos + 22:pos + 30]
            fmt = struct.unpack(">h", data[pos + 32:pos + 34])[0]
            if asc > 0 and desc <= 0 and reserved == b"\0" * 8 and fmt == 0:
                found["hhea"] = (pos, 36)
                break
    # Sort by offset; assign heuristic lengths for tables without fixed sizes
    items = sorted(found.items(), key=lambda kv: kv[1][0])
    tables = {}
    for i, (tag, (off, ln)) in enumerate(items):
        if ln is None:
            nxt = items[i + 1][1][0] if i + 1 < len(items) else len(data)
            ln = nxt - off
        tables[tag] = data[off:off + ln]
    return tables


# --------------------------------------------------------------------------
# Loading
# --------------------------------------------------------------------------
def load_raw(data):
    """
    Returns (kind, fonts, notes) where kind is 'sfnt' or 'ttc' and fonts is a list
    of RawSfnt.  Never raises for a merely damaged header; raises SfntError only
    when nothing resembling a table directory can be found.
    """
    notes = []
    if len(data) < 12:
        raise SfntError("file is far too small to be an sfnt font")
    magic = data[:4]
    if magic == SFNT_TTCF:
        return "ttc", _load_ttc(data, notes), notes

    base = 0
    if magic not in VALID_SFNT_VERSIONS:
        # typ1 / bhed etc. are not Windows fonts; we treat them as sfnt anyway
        b, cnt = scan_for_directory(data)
        if b is None:
            tables = scan_for_tables(data)
            if not tables:
                raise SfntError("no table directory and no recognisable tables found")
            notes.append("table directory destroyed - %d tables located by content scan: %s" % (
                len(tables), ",".join(sorted(tables))))
            f = RawSfnt(SFNT_TT)
            f.tables = tables
            f.notes = list(notes)
            return "sfnt", [f], notes
        base = b
        notes.append("invalid sfntVersion %r - table directory recovered at offset %d" % (magic, base))
    try:
        ver, entries, n2 = parse_directory(data, base)
    except SfntError:
        # directory is junk - try scanning for it elsewhere
        b, cnt = scan_for_directory(data)
        if b is None or b == base:
            tables = scan_for_tables(data)
            if not tables:
                raise
            notes.append("table directory unusable - %d tables located by content scan" % len(tables))
            f = RawSfnt(SFNT_TT)
            f.tables = tables
            f.notes = list(notes)
            return "sfnt", [f], notes
        notes.append("table directory unusable at 0 - alternative directory found at %d" % b)
        ver, entries, n2 = parse_directory(data, b)
    notes.extend(n2)
    font = RawSfnt(ver if ver in VALID_SFNT_VERSIONS else SFNT_TT)
    if ver not in VALID_SFNT_VERSIONS:
        notes.append("sfntVersion %r replaced" % ver)
    _entries_to_font(font, entries, data, notes)
    return "sfnt", [font], notes


def _entries_to_font(font, entries, data, notes):
    seen = {}
    for e in entries:
        if e.tag in seen:
            notes.append("duplicate table %s - keeping first" % e.tag)
            continue
        if e.length == 0 and e.tag not in ("DSIG",):
            notes.append("empty table %s dropped" % e.tag)
            continue
        seen[e.tag] = e
        font.tables[e.tag] = e.data
        font.original_order.append(e.tag)
        if e.truncated:
            font.notes.append("table %s was truncated" % e.tag)
    # verify checksums (informational)
    bad = []
    for e in entries:
        if e.tag not in seen or seen[e.tag] is not e:
            continue
        d = e.data
        if e.tag == "head" and len(d) >= 12:
            d = d[:8] + b"\0\0\0\0" + d[12:]
        if calc_checksum(d) != e.checksum:
            bad.append(e.tag)
    if bad:
        notes.append("bad table checksums: %s" % ",".join(bad))
    # overlap check
    sorted_e = sorted(seen.values(), key=lambda x: x.offset)
    for a, b in zip(sorted_e, sorted_e[1:]):
        if a.offset + a.length > b.offset:
            notes.append("tables %s and %s overlap" % (a.tag, b.tag))
    mis = [e.tag for e in seen.values() if e.offset % 4]
    if mis:
        notes.append("misaligned tables (offset not multiple of 4): %s" % ",".join(mis))
    tags = [e.tag for e in entries]
    if tags != sorted(tags):
        notes.append("table directory not sorted by tag")
    # sfntVersion / content mismatch
    if font.has_cff() and font.sfnt_version != SFNT_OTTO:
        notes.append("CFF font with sfntVersion %r - should be OTTO" % font.sfnt_version)
    if not font.has_cff() and font.sfnt_version == SFNT_OTTO:
        notes.append("OTTO sfntVersion without CFF table")


def _load_ttc(data, notes):
    if len(data) < 12:
        raise SfntError("ttc header truncated")
    tag, version, num_fonts = struct.unpack(">4sLL", data[:12])
    if num_fonts == 0 or num_fonts > 256:
        raise SfntError("implausible ttc numFonts=%d" % num_fonts)
    offsets = []
    for i in range(num_fonts):
        pos = 12 + 4 * i
        if pos + 4 > len(data):
            notes.append("ttc offset table truncated")
            break
        off = struct.unpack(">L", data[pos:pos + 4])[0]
        if off + 12 > len(data):
            notes.append("ttc subfont %d offset %d beyond EOF - dropped" % (i, off))
            continue
        offsets.append(off)
    fonts = []
    for i, off in enumerate(offsets):
        try:
            ver, entries, n2 = parse_directory(data, off)
        except SfntError as e:
            notes.append("ttc subfont %d: unusable directory (%s) - dropped" % (i, e))
            continue
        f = RawSfnt(ver if ver in VALID_SFNT_VERSIONS else SFNT_TT)
        _entries_to_font(f, entries, data, f.notes)
        f.notes.extend(n2)
        fonts.append(f)
    if not fonts:
        raise SfntError("no usable subfonts in collection")
    return fonts


# --------------------------------------------------------------------------
# Building
# --------------------------------------------------------------------------
def _dir_numbers(n):
    es = int(math.floor(math.log(n, 2)))
    sr = (2 ** es) * 16
    return sr, es, n * 16 - sr


def _pad4(b):
    return b + b"\0" * ((4 - len(b) % 4) % 4)


def build_sfnt(tables, sfnt_version=None):
    """
    Build a complete sfnt file from {tag: bytes}.  Tables are written sorted by
    tag (as the directory must be), 4-byte aligned, with correct checksums and a
    correct head.checkSumAdjustment.
    """
    tables = {tag_str(tag_bytes(t)): bytes(d) for t, d in tables.items() if d is not None}
    if not tables:
        raise SfntError("no tables to write")
    if sfnt_version is None or sfnt_version not in VALID_SFNT_VERSIONS:
        sfnt_version = SFNT_OTTO if ("CFF " in tables or "CFF2" in tables) else SFNT_TT
    if "CFF " in tables or "CFF2" in tables:
        sfnt_version = SFNT_OTTO
    elif sfnt_version == SFNT_OTTO:
        sfnt_version = SFNT_TT
    if "head" in tables and len(tables["head"]) >= 12:
        h = tables["head"]
        tables["head"] = h[:8] + b"\0\0\0\0" + h[12:]
    tags = sorted(tables)
    n = len(tags)
    sr, es, rs = _dir_numbers(n)
    header = struct.pack(">4sHHHH", sfnt_version, n, sr, es, rs)
    offset = 12 + 16 * n
    directory = b""
    body = b""
    # Recommended physical order (OpenType spec) is optional; the *directory*
    # must be sorted.  We write bodies in sorted order too - simple and valid.
    for t in tags:
        d = tables[t]
        directory += struct.pack(">4sLLL", tag_bytes(t), calc_checksum(d), offset, len(d))
        pd = _pad4(d)
        body += pd
        offset += len(pd)
    out = header + directory + body
    if "head" in tables and len(tables["head"]) >= 12:
        adj = (0xB1B0AFBA - calc_checksum(out)) & 0xFFFFFFFF
        hoff = 12 + 16 * tags.index("head")
        head_off = struct.unpack(">L", out[hoff + 8:hoff + 12])[0]
        out = out[:head_off + 8] + struct.pack(">L", adj) + out[head_off + 12:]
    return out


def build_ttc(font_tables_list, sfnt_versions=None):
    """
    Build a TrueType/OpenType collection from a list of {tag: bytes} dicts.
    Identical tables (same bytes) are shared between subfonts.
    """
    n = len(font_tables_list)
    if n == 0:
        raise SfntError("no subfonts")
    if sfnt_versions is None:
        sfnt_versions = [None] * n
    # Normalise head.checkSumAdjustment to 0 before dedupe (we cannot make a
    # per-file adjustment meaningful for shared tables; fontTools does the same).
    norm = []
    for tables in font_tables_list:
        t = {tag_str(tag_bytes(k)): bytes(v) for k, v in tables.items()}
        if "head" in t and len(t["head"]) >= 12:
            h = t["head"]
            t["head"] = h[:8] + b"\0\0\0\0" + h[12:]
        norm.append(t)
    header = struct.pack(">4sLL", SFNT_TTCF, 0x00010000, n)
    offset_table_size = 4 * n
    pos = 12 + offset_table_size
    dir_sizes = [12 + 16 * len(t) for t in norm]
    font_offsets = []
    for s in dir_sizes:
        font_offsets.append(pos)
        pos += s
    # unique tables
    blob_offsets = {}
    body = b""
    body_start = pos
    for t in norm:
        for tag in sorted(t):
            key = (tag, t[tag])
            if key in blob_offsets:
                continue
            blob_offsets[key] = body_start + len(body)
            body += _pad4(t[tag])
    out = header + b"".join(struct.pack(">L", o) for o in font_offsets)
    for i, t in enumerate(norm):
        tags = sorted(t)
        sv = sfnt_versions[i]
        if sv not in VALID_SFNT_VERSIONS:
            sv = SFNT_OTTO if ("CFF " in t or "CFF2" in t) else SFNT_TT
        sr, es, rs = _dir_numbers(len(tags))
        out += struct.pack(">4sHHHH", sv, len(tags), sr, es, rs)
        for tag in tags:
            d = t[tag]
            out += struct.pack(">4sLLL", tag_bytes(tag), calc_checksum(d), blob_offsets[(tag, d)], len(d))
    out += body
    return out


# --------------------------------------------------------------------------
# Structural validation of a finished file (Windows style rules)
# --------------------------------------------------------------------------
def structural_problems(data):
    """
    Pure-bytes checks of the sfnt container.  Returns list of problem strings.
    Empty list == the container is clean.
    """
    probs = []
    if len(data) < 12:
        return ["too small"]
    magic = data[:4]
    bases = []
    if magic == SFNT_TTCF:
        tag, version, num_fonts = struct.unpack(">4sLL", data[:12])
        for i in range(num_fonts):
            bases.append(struct.unpack(">L", data[12 + 4 * i:16 + 4 * i])[0])
    elif magic in VALID_SFNT_VERSIONS:
        bases = [0]
    else:
        return ["invalid sfntVersion %r" % magic]
    for base in bases:
        try:
            ver, entries, notes = parse_directory(data, base)
        except SfntError as e:
            probs.append(str(e))
            continue
        for nt in notes:
            probs.append(nt)
        tags = [e.tag for e in entries]
        if tags != sorted(tags):
            probs.append("directory not sorted")
        if len(set(tags)) != len(tags):
            probs.append("duplicate tables")
        for e in entries:
            if e.offset % 4:
                probs.append("table %s misaligned" % e.tag)
            d = e.data
            if e.tag == "head":
                d = d[:8] + b"\0\0\0\0" + d[12:]
            if calc_checksum(d) != e.checksum:
                probs.append("checksum %s" % e.tag)
        se = sorted(entries, key=lambda x: x.offset)
        for a, b in zip(se, se[1:]):
            if a.offset + a.length > b.offset:
                probs.append("overlap %s/%s" % (a.tag, b.tag))
        has_cff = "CFF " in tags or "CFF2" in tags
        if has_cff and ver != SFNT_OTTO:
            probs.append("CFF font not tagged OTTO")
        if not has_cff and ver == SFNT_OTTO:
            probs.append("OTTO without CFF")
        req = REQUIRED_CFF if has_cff else REQUIRED_TT
        for r in req:
            if r not in tags:
                probs.append("missing required table %s" % r)
        if magic != SFNT_TTCF and "head" in tags:
            e = [x for x in entries if x.tag == "head"][0]
            if len(e.data) >= 12:
                stored = struct.unpack(">L", e.data[8:12])[0]
                d2 = data[:e.offset + 8] + b"\0\0\0\0" + data[e.offset + 12:]
                if (0xB1B0AFBA - calc_checksum(d2)) & 0xFFFFFFFF != stored:
                    probs.append("head.checkSumAdjustment wrong")
    return probs
