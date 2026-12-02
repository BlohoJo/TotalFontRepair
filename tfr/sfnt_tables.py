"""
Per-table content repair for TrueType / OpenType fonts.

The entry point is `repair_tables(raw, log, opts)`, which takes a RawSfnt (bytes
per table) and returns new {tag: bytes} with every table either validated as
parseable or repaired / rebuilt / dropped.  Only *invalid* data is changed;
tables that parse and are consistent are passed through byte-for-byte.
"""
import io
import logging
import math
import re
import struct
import unicodedata

from fontTools.ttLib import TTFont, newTable
from fontTools.ttLib.tables._g_l_y_f import Glyph, GlyphComponent
from fontTools.ttLib.tables._c_m_a_p import CmapSubtable
from fontTools.ttLib.tables._n_a_m_e import NameRecord
from fontTools.ttLib.tables.O_S_2f_2 import Panose
from fontTools.misc.textTools import tostr
from fontTools import agl

from .sfnt_raw import RawSfnt, build_sfnt, SFNT_OTTO, SFNT_TT

logging.getLogger("fontTools").setLevel(logging.CRITICAL)

OPTIONAL_DROPPABLE = {
    "hdmx", "LTSH", "VDMX", "PCLT", "DSIG", "gasp", "FFTM", "webf", "meta", "TSI0",
    "TSI1", "TSI2", "TSI3", "TSI5", "PfEd", "TTFA", "bdat", "bloc", "EBDT", "EBLC",
    "EBSC", "sbix", "Zapf", "fdsc", "feat", "mort", "morx", "trak", "prop", "lcar",
    "opbd", "bsln", "just", "acnt", "ankr", "kerx", "ltag", "xref", "MERG", "hsty",
    "fmtx", "fond", "JSTF", "BASE", "MATH", "VORG", "COLR", "CPAL", "SVG ", "CBDT",
    "CBLC", "gcid", "Silf", "Glat", "Gloc", "Feat", "Sill", "DISG",
}
LAYOUT_TABLES = {"GSUB", "GPOS", "GDEF"}
VARIATION_TABLES = {"fvar", "gvar", "avar", "cvar", "HVAR", "VVAR", "MVAR", "STAT"}
HINT_TABLES = {"fpgm", "prep", "cvt "}
HINT_DEPENDENT = {"hdmx", "LTSH", "VDMX"}

CTRL_RE = re.compile("[\x00-\x1f\x7f-\x9f]")


class RepairLog(object):
    """Collects what was done to a font."""

    def __init__(self):
        self.items = []
        self.glyphs_total = 0
        self.glyphs_lost = 0
        self.kerning_lost = False
        self.hinting_removed = False
        self.names_synthesized = False

    def add(self, msg):
        self.items.append(msg)

    def __str__(self):
        return "; ".join(self.items)


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _open(tables, sfnt_version=None):
    data = build_sfnt(tables, sfnt_version)
    return TTFont(io.BytesIO(data), lazy=True, recalcBBoxes=False, recalcTimestamp=False)


def _try(fn, *a, **k):
    try:
        return fn(*a, **k), None
    except Exception as e:  # noqa
        return None, "%s: %s" % (type(e).__name__, str(e)[:120])


def table_errors(tt, tags=None, roundtrip=True):
    """Try to decompile (and, for non-core tables, recompile) each table,
    returning {tag: error}.  Some fontTools tables decompile lazily, so a
    truncated hdmx/gvar only fails when it is actually used."""
    errs = {}
    for tag in (tags or tt.keys()):
        if tag == "GlyphOrder":
            continue
        try:
            tbl = tt[tag]
            if tag == "gvar":
                tbl.ensureDecompiled()
                _ = {k: list(v) for k, v in tbl.variations.items()}
            elif tag in ("hdmx",):
                for ppem, rec in tbl.hdmx.items():
                    _ = list(rec.values())
            elif tag in ("GSUB", "GPOS", "GDEF", "BASE", "JSTF", "MATH"):
                tbl.ensureDecompiled()
            if roundtrip and tag not in ("glyf", "loca", "CFF ", "CFF2", "head", "hhea", "hmtx", "maxp", "cmap", "name", "post", "OS/2", "vhea", "vmtx"):
                tbl.compile(tt)
        except Exception as e:  # noqa
            errs[tag] = "%s: %s" % (type(e).__name__, str(e)[:120])
    return errs


def clean_text(s):
    s = CTRL_RE.sub("", s)
    s = s.replace("\ufffd", "")
    return s.strip()


def ps_name_from(s):
    s = unicodedata.normalize("NFKD", s)
    s = "".join(ch for ch in s if 33 <= ord(ch) <= 126 and ch not in "[](){}<>/%")
    return s[:63] or "Font"


def filename_stem(name):
    """Human name derived from a file name, stripping corpus prefixes."""
    stem = re.sub(r"\.[^.]+$", "", name)
    stem = re.sub(r"^(\[REPAIRED\]-|\(INV\)|\(BAD\)|\(OK\))+", "", stem)
    stem = re.sub(r"\s*\((COPY \d+|\d+)\)\s*$", "", stem)
    stem = clean_text(stem)
    return stem or "Font"


# --------------------------------------------------------------------------
# glyf / loca
# --------------------------------------------------------------------------
def _glyph_length_at(g, pos):
    """Compute the byte length of the glyph record starting at `pos` in glyf.
    Raises ValueError if the record is implausible."""
    n = len(g)
    if pos + 10 > n:
        raise ValueError("header beyond end")
    nc, xmin, ymin, xmax, ymax = struct.unpack(">hhhhh", g[pos:pos + 10])
    if xmin > xmax or ymin > ymax:
        raise ValueError("bad bbox")
    p = pos + 10
    if nc >= 0:
        if nc > 4096:
            raise ValueError("too many contours")
        if p + 2 * nc + 2 > n:
            raise ValueError("endPts beyond end")
        end_pts = struct.unpack(">%dH" % nc, g[p:p + 2 * nc]) if nc else ()
        p += 2 * nc
        for a, b in zip(end_pts, end_pts[1:]):
            if b <= a:
                raise ValueError("endPts not increasing")
        npts = (end_pts[-1] + 1) if nc else 0
        il = struct.unpack(">H", g[p:p + 2])[0]
        p += 2
        if p + il > n:
            raise ValueError("instructions beyond end")
        p += il
        # flags
        xbytes = ybytes = 0
        i = 0
        while i < npts:
            if p >= n:
                raise ValueError("flags beyond end")
            f = g[p]
            p += 1
            rep = 1
            if f & 8:
                if p >= n:
                    raise ValueError("repeat beyond end")
                rep += g[p]
                p += 1
            rep = min(rep, npts - i)
            if f & 2:
                xbytes += rep
            elif not (f & 16):
                xbytes += 2 * rep
            if f & 4:
                ybytes += rep
            elif not (f & 32):
                ybytes += 2 * rep
            i += rep
        p += xbytes + ybytes
        if p > n:
            raise ValueError("coordinates beyond end")
        return p - pos
    else:
        if nc != -1:
            raise ValueError("bad numberOfContours %d" % nc)
        have_instr = False
        guard = 0
        while True:
            guard += 1
            if guard > 1000 or p + 4 > n:
                raise ValueError("component list beyond end")
            flags, gi = struct.unpack(">HH", g[p:p + 4])
            p += 4
            p += 4 if flags & 1 else 2
            if flags & 8:
                p += 2
            elif flags & 0x40:
                p += 4
            elif flags & 0x80:
                p += 8
            if flags & 0x100:
                have_instr = True
            if not (flags & 0x20):
                break
        if have_instr:
            if p + 2 > n:
                raise ValueError("instr len beyond end")
            il = struct.unpack(">H", g[p:p + 2])[0]
            p += 2 + il
        if p > n:
            raise ValueError("composite beyond end")
        return p - pos


def _sane_header(g, q):
    """Header at q parses and has a believable contour count / bbox."""
    try:
        ln = _glyph_length_at(g, q)
    except ValueError:
        return None
    nc, xmin, ymin, xmax, ymax = struct.unpack(">hhhhh", g[q:q + 10])
    if nc > 300 or max(abs(xmin), abs(ymin), abs(xmax), abs(ymax)) > 16384:
        return None
    return ln


def _next_glyph_start(g, pos, limit):
    """Given that a glyph ended at pos (unpadded), find the start of the next
    glyph record, honouring 2/4 byte padding conventions.  Aligned candidates
    are tried first: an odd offset is only accepted when nothing aligned parses,
    because random bytes at an odd offset frequently *look* like a glyph header
    (e.g. 0 contours followed by a huge instruction count) and swallow kilobytes."""
    if pos >= limit:
        return limit
    cands = []
    if pos % 2:
        cands = [pos + 1, pos + 3, pos]
    else:
        cands = [pos, pos + 2]
    # first pass: sane header AND the record after it parses too (or reaches the end)
    for q in cands:
        if q >= limit:
            return limit
        ln = _sane_header(g, q)
        if ln is None:
            continue
        end = q + ln
        if end >= limit - 1:
            return q
        for q2 in ([end, end + 2] if end % 2 == 0 else [end + 1, end + 3, end]):
            if q2 >= limit or _sane_header(g, q2) is not None:
                return q
    # second pass: anything that parses at all
    for q in cands:
        if q >= limit:
            return limit
        try:
            _glyph_length_at(g, q)
            return q
        except ValueError:
            continue
    return None


def _plausible_glyph(g, pos):
    """Stricter test used when re-synchronising inside damaged glyf data: the
    record must parse and have a sane bbox/contour count, and must be followed
    by another parseable record (or the end of the table)."""
    try:
        ln = _glyph_length_at(g, pos)
    except ValueError:
        return None
    nc, xmin, ymin, xmax, ymax = struct.unpack(">hhhhh", g[pos:pos + 10])
    if nc > 300 or max(abs(xmin), abs(ymin), abs(xmax), abs(ymax)) > 16384 or ln < 12:
        return None
    end = pos + ln
    if end >= len(g) - 1:
        return ln
    nxt = _next_glyph_start(g, end, len(g))
    if nxt is None:
        return None
    return ln


def scan_glyf(g, max_glyphs=65535, resync=True, info=None):
    """Rebuild loca offsets by walking glyf.  Returns list of offsets (len n+1).
    When the stream loses sync, scan forward for the next plausible glyph
    record (recorded in info['resyncs'] as (lost_from, resumed_at))."""
    offsets = [0]
    pos = 0
    n = len(g)
    if info is not None:
        info.setdefault("resyncs", [])
    while pos < n and len(offsets) - 1 < max_glyphs:
        # A long run of zero bytes is lost data (or trailing padding), not hundreds of
        # 12-byte empty glyphs: skip it as one gap.
        zl = min(48, n - pos)
        if zl >= 24 and g[pos:pos + zl] == b"\0" * zl:
            q = pos
            while q < n and g[q] == 0:
                q += 1
            if info is not None:
                info.setdefault("zero_gaps", []).append((pos, q))
            if q >= n - 12:
                break
            if offsets[-1] != q:
                offsets.append(q)   # the gap counts as one (empty) glyph slot
            pos = q
            continue
        try:
            ln = _glyph_length_at(g, pos)
            end = pos + ln
            nxt = _next_glyph_start(g, end, n)
        except ValueError:
            nxt = None
            end = pos
        if nxt is None:
            if end > pos:
                offsets.append(end)
                pos = end
            if not resync or pos >= n - 12:
                break
            # resync: look for the next plausible glyph (even offsets first)
            found = None
            for q in list(range(pos + (pos % 2), n - 12, 2)) + list(range(pos + 1 - (pos % 2), n - 12, 2)):
                if _plausible_glyph(g, q):
                    found = q
                    break
            if found is None:
                break
            if info is not None:
                info["resyncs"].append((pos, found))
            # the gap becomes one (empty) glyph slot so later indices are not shifted by the gap itself
            offsets.append(found) if offsets[-1] != found else None
            pos = found
            continue
        offsets.append(nxt)
        pos = nxt
    return offsets


def _parse_loca(data, fmt, count=None):
    if fmt == 0:
        n = len(data) // 2
        vals = [v * 2 for v in struct.unpack(">%dH" % n, data[:2 * n])]
    else:
        n = len(data) // 4
        vals = list(struct.unpack(">%dL" % n, data[:4 * n]))
    return vals


def _loca_valid(vals, glyf_len, num_glyphs=None):
    if len(vals) < 2:
        return False
    if num_glyphs is not None and len(vals) != num_glyphs + 1:
        return False
    prev = vals[0]
    if prev != 0 and prev > glyf_len:
        return False
    for v in vals[1:]:
        if v < prev or v > glyf_len:
            return False
        prev = v
    return True


def fix_glyf_loca(tables, num_glyphs, log):
    """
    Make loca consistent with glyf (and vice versa).  Returns the number of
    glyphs the loca now describes.  Mutates `tables` (bytes) when needed.
    """
    if "glyf" not in tables:
        return num_glyphs
    glyf = tables["glyf"]
    loca = tables.get("loca", b"")
    head = tables.get("head", b"")
    fmt = None
    if len(head) >= 54:
        fmt = struct.unpack(">h", head[50:52])[0]
        if fmt not in (0, 1):
            fmt = None
    candidates = []
    for f in ([fmt] if fmt is not None else []) + [x for x in (0, 1) if x != fmt]:
        vals = _parse_loca(loca, f)
        candidates.append((f, vals))
    chosen = None
    for f, vals in candidates:
        if _loca_valid(vals, len(glyf), num_glyphs):
            chosen = (f, vals)
            break
    if chosen is None:
        # accept loca with a count that disagrees with maxp but is otherwise sane
        for f, vals in candidates:
            if _loca_valid(vals, len(glyf)) and len(vals) >= 2:
                chosen = (f, vals)
                log.add("loca has %d entries but maxp says %d glyphs - using loca" % (len(vals) - 1, num_glyphs or -1))
                break
    if chosen is None:
        # Try to salvage a valid prefix and extend by scanning glyf
        best = None
        for f, vals in candidates:
            good = [vals[0]] if vals and vals[0] <= len(glyf) else [0]
            for v in vals[1:]:
                if v < good[-1] or v > len(glyf):
                    break
                good.append(v)
            if best is None or len(good) > len(best[1]):
                best = (f, good)
        f, good = best if best else (1, [0])
        if len(good) < 2:
            good = [0]
        # scan from last good offset
        info = {}
        rest = scan_glyf(glyf[good[-1]:], (num_glyphs or 65535) - (len(good) - 1), info=info)
        vals = good + [good[-1] + r for r in rest[1:]]
        if info.get("resyncs"):
            log.add("glyf data lost sync %d time(s) (first at byte %d); glyphs after a damaged region were recovered "
                    "but their glyph indices may be shifted relative to cmap/hmtx" % (len(info["resyncs"]), good[-1] + info["resyncs"][0][0]))
        if info.get("zero_gaps"):
            log.add("glyf contains %d zero-filled region(s) totalling %d bytes - glyph data there is lost" % (
                len(info["zero_gaps"]), sum(b - a for a, b in info["zero_gaps"])))
        if num_glyphs and len(vals) > num_glyphs + 1:
            vals = vals[:num_glyphs + 1]
        if len(vals) < 2:
            vals = [0, len(glyf)]
        chosen = (1, vals)
        log.add("loca rebuilt by scanning glyf (%d entries valid, %d recovered by scan)" % (
            len(good) - 1, len(vals) - len(good)))
    f, vals = chosen
    rebuilt_by_scan = any(i.startswith("loca rebuilt by scanning") for i in log.items)
    # A loca that is structurally valid but degenerate (e.g. all zeros, or offsets that stop
    # long before the end of glyf) would turn a font full of outlines into empty glyphs.
    # If the loca accounts for less than half of a substantial glyf, see whether walking glyf
    # finds the real glyphs instead.
    if len(glyf) >= 1024 and vals[-1] < len(glyf) * 0.5:
        info = {}
        scanned = scan_glyf(glyf, num_glyphs or 65535, info=info)
        n_scanned = len(scanned) - 1
        n_nonempty_loca = sum(1 for a, b in zip(vals, vals[1:]) if b > a)
        if n_scanned >= max(8, n_nonempty_loca * 2) and scanned[-1] > vals[-1] and scanned[-1] >= len(glyf) * 0.5:
            log.add("loca was degenerate (described %d bytes of the %d-byte glyf table, %d non-empty glyphs) - "
                    "rebuilt by scanning glyf (%d glyphs found)" % (vals[-1], len(glyf), n_nonempty_loca, n_scanned))
            if num_glyphs and n_scanned > num_glyphs:
                scanned = scanned[:num_glyphs + 1]
            if info.get("resyncs"):
                log.add("glyf data lost sync %d time(s) during the scan" % len(info["resyncs"]))
            if info.get("zero_gaps"):
                log.add("glyf contains %d zero-filled region(s) totalling %d bytes - glyph data there is lost" % (
                    len(info["zero_gaps"]), sum(b - a for a, b in info["zero_gaps"])))
            f, vals = 1, scanned
            rebuilt_by_scan = True
    n = len(vals) - 1
    if num_glyphs and n < num_glyphs:
        # fewer glyphs than maxp - pad with empty glyphs
        vals = vals + [vals[-1]] * (num_glyphs - n)
        if rebuilt_by_scan:
            # the scan could not find these glyphs' data - they are genuinely lost
            log.glyphs_lost += num_glyphs - n
            log.add("loca padded from %d to %d glyphs - the outlines of the %d missing glyphs could not be found in glyf (lost)" % (n, num_glyphs, num_glyphs - n))
        else:
            log.add("loca padded from %d to %d glyphs (empty glyphs added)" % (n, num_glyphs))
        n = num_glyphs
    if vals[-1] < len(glyf):
        pass  # trailing junk in glyf is harmless
    # Keep the original loca format when it is still representable in it;
    # otherwise choose the smallest valid format.
    can_short = vals[-1] <= 0x1FFFE and all(v % 2 == 0 for v in vals)
    if f == 0 and can_short:
        new_fmt = 0
    elif f == 1:
        new_fmt = 1
    else:
        new_fmt = 0 if can_short else 1
    if new_fmt == 0:
        new_loca = struct.pack(">%dH" % len(vals), *[v // 2 for v in vals])
    else:
        new_loca = struct.pack(">%dL" % len(vals), *vals)
    if new_loca != loca:
        tables["loca"] = new_loca
        if loca[:len(new_loca)] == new_loca:
            log.add("loca had %d trailing bytes - trimmed" % (len(loca) - len(new_loca)))
        else:
            log.add("loca rewritten (format %d, %d entries)" % (new_fmt, len(vals)))
    if len(head) >= 54 and struct.unpack(">h", head[50:52])[0] != new_fmt:
        tables["head"] = head[:50] + struct.pack(">h", new_fmt) + head[52:]
        log.add("head.indexToLocFormat corrected to %d" % new_fmt)
    return n


def validate_glyphs(tt, log, repair=True):
    """Decompile every glyf glyph; blank out those that cannot be parsed.
    Returns number of bad glyphs."""
    glyf = tt["glyf"]
    order = tt.getGlyphOrder()
    n = len(order)
    bad = 0
    names = set(order)
    for gname in order:
        try:
            g = glyf.glyphs[gname]
            g.expand(glyf)
            if g.isComposite():
                comps = []
                for c in g.components:
                    if c.glyphName in names and c.glyphName != gname:
                        comps.append(c)
                if len(comps) != len(g.components):
                    if not repair:
                        bad += 1
                        continue
                    g.components = comps
                    if not comps:
                        g.numberOfContours = 0
                        g.__dict__.pop("components", None)
                        g.data = b""
                    bad += 1
                    continue
            elif g.numberOfContours > 0:
                # sanity: coordinates / flags arrays consistent
                if len(g.coordinates) != len(g.flags) or (g.endPtsOfContours and g.endPtsOfContours[-1] + 1 != len(g.coordinates)):
                    raise ValueError("inconsistent point arrays")
                prev = -1
                for e in g.endPtsOfContours:
                    if e <= prev:
                        raise ValueError("endPts not increasing")
                    prev = e
                for x, y in g.coordinates:
                    if not (-32768 <= x <= 32767 and -32768 <= y <= 32767):
                        raise ValueError("coordinate out of int16 range")
            # compile check
            g.compile(glyf)
        except Exception:  # noqa
            bad += 1
            if repair:
                glyf.glyphs[gname] = Glyph()
    if bad and repair:
        log.add("%d of %d glyf glyphs were corrupt and replaced by empty glyphs" % (bad, n))
    log.glyphs_total = n
    log.glyphs_lost += bad if repair else 0
    return bad


# --------------------------------------------------------------------------
# head / maxp / hhea / hmtx
# --------------------------------------------------------------------------
def fix_head(tables, log, upem_hint=None):
    head = tables.get("head", b"")
    changed = False
    if len(head) < 54:
        new = bytearray(54)
        struct.pack_into(">L", new, 0, 0x00010000)
        struct.pack_into(">L", new, 4, 0x00010000)
        struct.pack_into(">L", new, 12, 0x5F0F3CF5)
        struct.pack_into(">H", new, 18, upem_hint or 1000)
        struct.pack_into(">H", new, 44, 3)
        struct.pack_into(">h", new, 46, 2)
        struct.pack_into(">h", new, 50, 1)
        # keep whatever prefix was there
        new[:len(head)] = head
        head = bytes(new)
        log.add("head table missing/truncated - rebuilt with defaults (%d bytes were present)" % len(tables.get("head", b"")))
        changed = True
    if len(head) > 54:
        head = head[:54]
        changed = True
        log.add("head table had trailing bytes - trimmed")
    magic = struct.unpack(">L", head[12:16])[0]
    if magic != 0x5F0F3CF5:
        head = head[:12] + struct.pack(">L", 0x5F0F3CF5) + head[16:]
        log.add("head.magicNumber fixed")
        changed = True
    if head[:4] != b"\x00\x01\x00\x00":
        head = b"\x00\x01\x00\x00" + head[4:]
        log.add("head.majorVersion/minorVersion set to 1.0")
        changed = True
    flags = struct.unpack(">H", head[16:18])[0]
    if flags & 0x8000:  # reserved bit 15 must be 0 (OTS rejects otherwise)
        head = head[:16] + struct.pack(">H", flags & 0x7FFF) + head[18:]
        changed = True
    upem = struct.unpack(">H", head[18:20])[0]
    if upem < 16 or upem > 16384:
        new_upem = upem_hint if upem_hint and 16 <= upem_hint <= 16384 else 1000
        head = head[:18] + struct.pack(">H", new_upem) + head[20:]
        log.add("head.unitsPerEm %d invalid - set to %d" % (upem, new_upem))
        changed = True
    xmin, ymin, xmax, ymax = struct.unpack(">hhhh", head[36:44])
    if xmin > xmax or ymin > ymax:
        head = head[:36] + struct.pack(">hhhh", min(xmin, xmax), min(ymin, ymax), max(xmin, xmax), max(ymin, ymax)) + head[44:]
        log.add("head bbox was inverted - fixed")
        changed = True
    fmt = struct.unpack(">h", head[50:52])[0]
    if fmt not in (0, 1):
        head = head[:50] + struct.pack(">h", 1) + head[52:]
        changed = True
    gdf = struct.unpack(">h", head[52:54])[0]
    if gdf != 0:
        head = head[:52] + struct.pack(">h", 0)
        changed = True
        log.add("head.glyphDataFormat set to 0")
    if changed:
        tables["head"] = head
    return changed


def fix_maxp(tables, num_glyphs, log):
    maxp = tables.get("maxp", b"")
    is_cff = "CFF " in tables or "CFF2" in tables
    if is_cff:
        if len(maxp) >= 6 and maxp[:4] == b"\x00\x00\x50\x00" and struct.unpack(">H", maxp[4:6])[0] == num_glyphs:
            if len(maxp) != 6:
                tables["maxp"] = maxp[:6]
                log.add("maxp trimmed to version 0.5 size")
            return
        tables["maxp"] = struct.pack(">LH", 0x00005000, num_glyphs)
        log.add("maxp rebuilt (version 0.5, %d glyphs)" % num_glyphs)
        return
    if len(maxp) >= 32 and maxp[:4] == b"\x00\x01\x00\x00":
        ng = struct.unpack(">H", maxp[4:6])[0]
        if ng != num_glyphs:
            tables["maxp"] = maxp[:4] + struct.pack(">H", num_glyphs) + maxp[6:32]
            log.add("maxp.numGlyphs %d corrected to %d" % (ng, num_glyphs))
        elif len(maxp) != 32:
            tables["maxp"] = maxp[:32]
        return
    # rebuild from scratch; values are recalculated later by fontTools
    new = bytearray(32)
    struct.pack_into(">LH", new, 0, 0x00010000, num_glyphs)
    struct.pack_into(">H", new, 30, 0)  # maxComponentDepth
    new[:min(len(maxp), 32)] = maxp[:32]
    struct.pack_into(">LH", new, 0, 0x00010000, num_glyphs)
    tables["maxp"] = bytes(new)
    log.add("maxp rebuilt (version 1.0, %d glyphs); limits recalculated" % num_glyphs)


def fix_hhea_hmtx(tables, num_glyphs, log):
    hhea = tables.get("hhea", b"")
    hmtx = tables.get("hmtx", b"")
    if len(hhea) < 36:
        new = bytearray(36)
        struct.pack_into(">L", new, 0, 0x00010000)
        new[:len(hhea)] = hhea
        if len(hhea) < 8:
            # ascent/descent from head bbox if possible
            head = tables.get("head", b"")
            asc, desc = (750, -250)
            if len(head) >= 44:
                _, ymin, _, ymax = struct.unpack(">hhhh", head[36:44])
                if ymax > 0:
                    asc, desc = ymax, min(ymin, 0)
            struct.pack_into(">hh", new, 4, asc, desc)
        struct.pack_into(">h", new, 32, 0)
        hhea = bytes(new)
        log.add("hhea table missing/truncated - rebuilt (%d bytes were present)" % len(tables.get("hhea", b"")))
    if len(hhea) > 36:
        hhea = hhea[:36]
    nhm = struct.unpack(">H", hhea[34:36])[0]
    changed = False
    if nhm == 0 or nhm > num_glyphs:
        # derive from hmtx size: 4*nhm + 2*(ng-nhm) = len
        if len(hmtx) >= 4:
            est = (len(hmtx) - 2 * num_glyphs) // 2
            if 1 <= est <= num_glyphs:
                nhm = est
            else:
                nhm = max(1, min(num_glyphs, len(hmtx) // 4))
        else:
            nhm = num_glyphs
        log.add("hhea.numberOfHMetrics invalid - set to %d" % nhm)
        hhea = hhea[:34] + struct.pack(">H", nhm)
        changed = True
    need = 4 * nhm + 2 * (num_glyphs - nhm)
    if len(hmtx) < need:
        missing = need - len(hmtx)
        # pad: if we are inside the long metrics, repeat last advance
        last_adv = 0
        if len(hmtx) >= 4:
            last_adv = struct.unpack(">H", hmtx[(min(len(hmtx) // 4, nhm) - 1) * 4:][:2])[0]
        if len(hmtx) < 4 * nhm:
            # pad long metrics
            cur = len(hmtx) - (len(hmtx) % 4)
            hmtx = hmtx[:cur]
            while len(hmtx) < 4 * nhm:
                hmtx += struct.pack(">Hh", last_adv, 0)
        hmtx = hmtx + b"\0" * (need - len(hmtx))
        log.add("hmtx was %d bytes short - padded (missing advances repeat last valid value)" % missing)
        tables["hmtx"] = hmtx
    elif len(hmtx) > need:
        tables["hmtx"] = hmtx[:need]
        log.add("hmtx had %d trailing bytes - trimmed" % (len(hmtx) - need))
    if hhea[:4] != b"\x00\x01\x00\x00":
        hhea = b"\x00\x01\x00\x00" + hhea[4:]
        changed = True
        log.add("hhea.version fixed")
    if hhea[22:30] != b"\0" * 8 or struct.unpack(">h", hhea[32:34])[0] != 0:
        hhea = hhea[:22] + b"\0" * 8 + hhea[30:32] + b"\0\0" + hhea[34:]
        changed = True
        log.add("hhea reserved fields / metricDataFormat cleared")
    if changed or hhea != tables.get("hhea"):
        tables["hhea"] = hhea
    if "vhea" in tables or "vmtx" in tables:
        vhea = tables.get("vhea", b"")
        vmtx = tables.get("vmtx", b"")
        ok = False
        if len(vhea) >= 36:
            nvm = struct.unpack(">H", vhea[34:36])[0]
            if 1 <= nvm <= num_glyphs and len(vmtx) >= 4 * nvm + 2 * (num_glyphs - nvm):
                ok = True
        if not ok:
            tables.pop("vhea", None)
            tables.pop("vmtx", None)
            log.add("vhea/vmtx inconsistent or truncated - removed (vertical metrics are not used by Windows for horizontal text)")


def infer_num_glyphs(tables, log):
    """Best estimate of the glyph count from whatever tables are intact."""
    cands = {}
    maxp = tables.get("maxp", b"")
    if len(maxp) >= 6:
        cands["maxp"] = struct.unpack(">H", maxp[4:6])[0]
    if "CFF " in tables:
        try:
            from fontTools.cffLib import CFFFontSet
            cff = CFFFontSet()
            cff.decompile(io.BytesIO(tables["CFF "]), None)
            cands["CFF"] = len(cff[0].CharStrings)
        except Exception:  # noqa
            pass
    if "glyf" in tables and "loca" in tables:
        glyf = tables["glyf"]
        head = tables.get("head", b"")
        fmts = []
        if len(head) >= 52:
            f = struct.unpack(">h", head[50:52])[0]
            if f in (0, 1):
                fmts.append(f)
        fmts += [x for x in (0, 1) if x not in fmts]
        for f in fmts:
            vals = _parse_loca(tables["loca"], f)
            if _loca_valid(vals, len(glyf)):
                cands["loca"] = len(vals) - 1
                break
    hhea = tables.get("hhea", b"")
    if len(hhea) >= 36 and "hmtx" in tables:
        nhm = struct.unpack(">H", hhea[34:36])[0]
        if nhm:
            rest = len(tables["hmtx"]) - 4 * nhm
            if rest >= 0:
                cands["hmtx"] = nhm + rest // 2
    if not cands:
        return 0, cands
    # Prefer agreement between maxp and an outline source
    if "maxp" in cands and cands["maxp"] > 0:
        if any(cands.get(k) == cands["maxp"] for k in ("loca", "CFF", "hmtx")):
            return cands["maxp"], cands
    for k in ("CFF", "loca", "maxp", "hmtx"):
        if k in cands and cands[k] > 0:
            if k != "maxp":
                log.add("glyph count taken from %s (%d); maxp said %s" % (k, cands[k], cands.get("maxp")))
            return cands[k], cands
    return 0, cands


# --------------------------------------------------------------------------
# OS/2
# --------------------------------------------------------------------------
OS2_SIZES = {0: 78, 1: 86, 2: 96, 3: 96, 4: 96, 5: 100}


def _weight_from_text(s):
    s = (s or "").lower()
    table = [("thin", 100), ("hairline", 100), ("extralight", 200), ("ultralight", 200), ("light", 300),
             ("regular", 400), ("book", 400), ("normal", 400), ("medium", 500), ("semibold", 600),
             ("demibold", 600), ("demi", 600), ("extrabold", 800), ("ultrabold", 800), ("heavy", 900),
             ("black", 900), ("bold", 700)]
    s2 = s.replace(" ", "").replace("-", "")
    for key, w in table:
        if key in s2:
            return w
    return None


def synthesize_os2(tt, log, name_hint=""):
    os2 = newTable("OS/2")
    os2.version = 4
    head = tt["head"]
    hhea = tt["hhea"]
    upem = head.unitsPerEm
    hmtx = tt["hmtx"].metrics if "hmtx" in tt else {}
    advs = [m[0] for m in hmtx.values() if m[0] > 0]
    os2.xAvgCharWidth = int(round(sum(advs) / len(advs))) if advs else 0
    sub = ""
    try:
        sub = tt["name"].getDebugName(2) or ""
        fam = tt["name"].getDebugName(1) or ""
    except Exception:  # noqa
        fam = ""
    w = _weight_from_text(sub) or _weight_from_text(fam) or (700 if head.macStyle & 1 else 400)
    os2.usWeightClass = w
    os2.usWidthClass = 5
    for key, wc in (("ultracondensed", 1), ("extracondensed", 2), ("condensed", 3), ("semicondensed", 4),
                    ("semiexpanded", 6), ("expanded", 7), ("extraexpanded", 8), ("ultraexpanded", 9), ("extended", 7)):
        if key in (sub + fam).lower().replace(" ", ""):
            os2.usWidthClass = wc
            break
    os2.fsType = 0
    os2.ySubscriptXSize = int(upem * 0.65)
    os2.ySubscriptYSize = int(upem * 0.6)
    os2.ySubscriptXOffset = 0
    os2.ySubscriptYOffset = int(upem * 0.075)
    os2.ySuperscriptXSize = int(upem * 0.65)
    os2.ySuperscriptYSize = int(upem * 0.6)
    os2.ySuperscriptXOffset = 0
    os2.ySuperscriptYOffset = int(upem * 0.35)
    os2.yStrikeoutSize = max(1, int(upem * 0.05))
    os2.yStrikeoutPosition = int(upem * 0.26)
    os2.sFamilyClass = 0
    os2.panose = Panose()
    for attr in ("bFamilyType", "bSerifStyle", "bWeight", "bProportion", "bContrast", "bStrokeVariation",
                 "bArmStyle", "bLetterForm", "bMidline", "bXHeight"):
        setattr(os2.panose, attr, 0)
    os2.ulUnicodeRange1 = os2.ulUnicodeRange2 = os2.ulUnicodeRange3 = os2.ulUnicodeRange4 = 0
    os2.achVendID = "UKWN"
    italic = bool(head.macStyle & 2) or "italic" in (sub + fam).lower() or "oblique" in (sub + fam).lower()
    bold = bool(head.macStyle & 1) or w >= 600
    sel = 0
    if italic:
        sel |= 1
    if bold:
        sel |= 0x20
    if not italic and not bold:
        sel |= 0x40
    os2.fsSelection = sel
    first, last = 0xFFFF, 0
    cmap = None
    try:
        cmap = tt["cmap"].getBestCmap() or {}
    except Exception:  # noqa
        cmap = {}
    if cmap:
        codes = sorted(cmap)
        first, last = codes[0], min(codes[-1], 0xFFFF)
    else:
        first, last = 0x20, 0x7E
    os2.usFirstCharIndex = first
    os2.usLastCharIndex = last
    os2.sTypoAscender = hhea.ascent
    os2.sTypoDescender = hhea.descent
    os2.sTypoLineGap = hhea.lineGap
    os2.usWinAscent = max(head.yMax, hhea.ascent, 0)
    os2.usWinDescent = max(-min(head.yMin, hhea.descent), 0)
    os2.ulCodePageRange1 = 0
    os2.ulCodePageRange2 = 0
    symbol = any(t.platformID == 3 and t.platEncID == 0 for t in tt["cmap"].tables) if "cmap" in tt else False
    if symbol and not cmap:
        os2.ulCodePageRange1 |= 1 << 31
    elif any(0x41 <= c <= 0x5A for c in cmap):
        os2.ulCodePageRange1 |= 1
    os2.sxHeight = 0
    os2.sCapHeight = 0
    try:
        gs = tt.getGlyphSet()
        from fontTools.pens.boundsPen import BoundsPen
        for ch, attr in ((0x78, "sxHeight"), (0x48, "sCapHeight")):
            gn = cmap.get(ch)
            if gn and gn in gs:
                bp = BoundsPen(gs)
                gs[gn].draw(bp)
                if bp.bounds:
                    setattr(os2, attr, int(bp.bounds[3]))
    except Exception:  # noqa
        pass
    os2.usDefaultChar = 0
    os2.usBreakChar = 32
    os2.usMaxContext = 0
    try:
        os2.recalcUnicodeRanges(tt)
    except Exception:  # noqa
        pass
    tt["OS/2"] = os2
    log.add("OS/2 table was missing - synthesized (version 4) from hhea/head/cmap/name")
    return os2


def fix_os2(tt, raw_tables, log, name_hint=""):
    data = raw_tables.get("OS/2")
    if data is None:
        synthesize_os2(tt, log, name_hint)
        return True
    changed = False
    if len(data) >= 2:
        ver = struct.unpack(">H", data[:2])[0]
        if ver > 5 or len(data) < OS2_SIZES.get(ver, 999):
            # Try to make the data fit a version by length
            fit = None
            for v in (5, 4, 3, 2, 1, 0):
                if len(data) >= OS2_SIZES[v]:
                    fit = v
                    break
            if fit is None:
                log.add("OS/2 table too short (%d bytes) - synthesized" % len(data))
                synthesize_os2(tt, log, name_hint)
                return True
            if ver > 5:
                log.add("OS/2 version %d invalid - interpreted as version %d" % (ver, fit))
            else:
                log.add("OS/2 version %d truncated (%d bytes) - downgraded to version %d" % (ver, len(data), fit))
            data = struct.pack(">H", fit) + data[2:OS2_SIZES[fit]]
            raw_tables["OS/2"] = data
            changed = True
    try:
        if changed:
            tt["OS/2"] = newTable("OS/2")
            tt["OS/2"].decompile(data, tt)
        os2 = tt["OS/2"]
    except Exception as e:  # noqa
        log.add("OS/2 unparseable (%s) - synthesized" % e)
        synthesize_os2(tt, log, name_hint)
        return True
    if not (1 <= os2.usWeightClass <= 1000):
        w = _weight_from_text(name_hint) or 400
        log.add("OS/2.usWeightClass %d invalid - set to %d" % (os2.usWeightClass, w))
        os2.usWeightClass = w
        changed = True
    if not (1 <= os2.usWidthClass <= 9):
        log.add("OS/2.usWidthClass %d invalid - set to 5" % os2.usWidthClass)
        os2.usWidthClass = 5
        changed = True
    sel = os2.fsSelection
    if (sel & 0x40) and (sel & 0x21):
        os2.fsSelection = sel & ~0x40
        log.add("OS/2.fsSelection had REGULAR together with BOLD/ITALIC - REGULAR cleared")
        changed = True
    if os2.usWinAscent == 0 and os2.usWinDescent == 0:
        head = tt["head"]
        os2.usWinAscent = max(head.yMax, 0)
        os2.usWinDescent = max(-head.yMin, 0)
        log.add("OS/2 usWinAscent/usWinDescent were 0 - set from head bbox")
        changed = True
    try:
        vend = os2.achVendID
        if any(ord(c) < 0x20 or ord(c) > 0x7E for c in vend):
            os2.achVendID = "UKWN"
            changed = True
    except Exception:  # noqa
        os2.achVendID = "UKWN"
        changed = True
    if os2.version >= 1 and (os2.ulCodePageRange1 == 0 and os2.ulCodePageRange2 == 0):
        try:
            cm = tt["cmap"]
            if any(t.platformID == 3 and t.platEncID == 0 for t in cm.tables):
                os2.ulCodePageRange1 = 1 << 31
            else:
                best = cm.getBestCmap() or {}
                if any(0x41 <= c <= 0x5A for c in best):
                    os2.ulCodePageRange1 = 1
            if os2.ulCodePageRange1:
                changed = True
                log.add("OS/2 code page ranges were empty - set")
        except Exception:  # noqa
            pass
    if changed:
        tt["OS/2"] = os2
    return changed


# --------------------------------------------------------------------------
# name
# --------------------------------------------------------------------------
def fix_name(tt, raw_tables, log, filename_hint=""):
    data = raw_tables.get("name")
    name = None
    if data is not None:
        try:
            name = tt["name"]
            _ = [r.string for r in name.names]
        except Exception as e:  # noqa
            log.add("name table unparseable (%s) - rebuilt" % e)
            name = None
    if name is None:
        name = newTable("name")
        name.names = []
        tt["name"] = name
    changed = False
    good = []
    for r in name.names:
        try:
            s = r.toUnicode()
        except Exception:  # noqa
            changed = True
            continue
        if r.platformID not in (0, 1, 3):
            changed = True
            continue
        cs = clean_text(s)
        if not cs.strip():
            # empty name records are useless and Windows rejects empty id 1/2/4/6
            changed = True
            continue
        if cs != s:
            changed = True
            r.string = cs
        if r.platformID == 1:
            try:
                cs.encode("mac_roman")
            except UnicodeEncodeError:
                changed = True
                continue
        if r.nameID == 6:
            ps = ps_name_from(cs)
            if ps != cs:
                r.string = ps
                changed = True
        good.append(r)
    if len(good) != len(name.names):
        log.add("%d name records were undecodable/empty/contained control characters - cleaned" % (len(name.names) - len(good)))
    name.names = good

    def get(nid):
        for pid, eid, lid in ((3, 1, 0x409), (3, 1, None), (3, 10, None), (3, 0, None), (0, None, None), (1, 0, 0), (1, None, None)):
            for r in name.names:
                if r.nameID != nid or r.platformID != pid:
                    continue
                if eid is not None and r.platEncID != eid:
                    continue
                if lid is not None and r.langID != lid:
                    continue
                try:
                    s = clean_text(r.toUnicode())
                except Exception:  # noqa
                    continue
                if s:
                    return s
        return None

    fam = get(1) or get(16)
    sub = get(2) or get(17)
    full = get(4)
    ps = get(6)
    hint = filename_stem(filename_hint) if filename_hint else ""
    if not fam or len(fam) < 1 or fam in (".", "-", "_"):
        fam = None
        if full:
            fam = full
        elif ps:
            fam = re.sub(r"[-].*$", "", ps)
        elif hint:
            fam = hint
        else:
            fam = "Unnamed Font"
        log.add("family name missing/invalid - set to %r" % fam)
        log.names_synthesized = True
        changed = True
    if not sub:
        try:
            ms = tt["head"].macStyle
        except Exception:  # noqa
            ms = 0
        sub = {0: "Regular", 1: "Bold", 2: "Italic", 3: "Bold Italic"}[ms & 3]
        changed = True
        log.add("subfamily name missing - set to %r" % sub)
    if not full:
        full = fam if sub == "Regular" else "%s %s" % (fam, sub)
        changed = True
        log.add("full name missing - set to %r" % full)
    if not ps:
        ps = ps_name_from(fam.replace(" ", "")) + ("" if sub == "Regular" else "-" + ps_name_from(sub.replace(" ", "")))
        changed = True
        log.add("PostScript name missing - set to %r" % ps)
    # Make sure Windows (3,1,0x409) records exist for 1,2,4,6
    have = set()
    for r in name.names:
        if r.platformID == 3 and r.platEncID in (1, 10):
            try:
                if clean_text(r.toUnicode()).strip():
                    have.add(r.nameID)
            except Exception:  # noqa
                pass
    for nid, val in ((1, fam), (2, sub), (4, full), (6, ps)):
        if nid not in have:
            name.setName(val, nid, 3, 1, 0x409)
            changed = True
    # If there is no Windows record at all for other useful ids, copy from mac
    for nid in (0, 3, 5, 7, 8, 9, 11, 12, 13, 14, 16, 17):
        if nid in have:
            continue
        v = get(nid)
        if v:
            name.setName(v, nid, 3, 1, 0x409)
            changed = True
    if 3 not in have and not get(3):
        name.setName("%s:%s" % (fam, full), 3, 3, 1, 0x409)
        changed = True
    # Make sure a Macintosh (1,0,0) family/full/ps exists too (harmless, helps some apps)
    mac_have = {r.nameID for r in name.names if r.platformID == 1}
    for nid, val in ((1, fam), (2, sub), (4, full), (6, ps)):
        if nid not in mac_have:
            try:
                val.encode("mac_roman")
                name.setName(val, nid, 1, 0, 0)
                changed = True
            except Exception:  # noqa
                pass
    if changed:
        name.names.sort()
        tt["name"] = name
    return changed


# --------------------------------------------------------------------------
# cmap
# --------------------------------------------------------------------------
def _salvage_cmap_subtables(data, tt):
    """Parse the cmap header manually and decompile each subtable separately."""
    subs = []
    if len(data) < 4:
        return subs
    ver, n = struct.unpack(">HH", data[:4])
    n = min(n, (len(data) - 4) // 8)
    for i in range(n):
        pid, eid, off = struct.unpack(">HHL", data[4 + 8 * i:12 + 8 * i])
        if off + 4 > len(data) or pid > 4:
            continue
        fmt = struct.unpack(">H", data[off:off + 2])[0]
        if fmt not in (0, 2, 4, 6, 8, 10, 12, 13, 14):
            continue
        try:
            st = CmapSubtable.newSubtable(fmt)
            st.platformID, st.platEncID = pid, eid
            st.decompile(data[off:], tt)
            if fmt == 14:
                continue
            _ = st.cmap
            subs.append(st)
        except Exception:  # noqa
            continue
    return subs


def fix_cmap(tt, raw_tables, log, num_glyphs):
    data = raw_tables.get("cmap")
    cmap = None
    changed = False
    if data is not None:
        try:
            cmap = tt["cmap"]
            for st in cmap.tables:
                _ = st.cmap
        except Exception as e:  # noqa
            log.add("cmap table unparseable as a whole (%s) - salvaging subtables individually" % str(e)[:80])
            cmap = None
    if cmap is None:
        cmap = newTable("cmap")
        cmap.tableVersion = 0
        cmap.tables = _salvage_cmap_subtables(data or b"", tt)
        log.add("%d cmap subtables salvaged" % len(cmap.tables))
        changed = True
    order = tt.getGlyphOrder()
    valid = set(order)
    if getattr(cmap, "tableVersion", 0) != 0:
        cmap.tableVersion = 0
        changed = True
        log.add("cmap version set to 0")
    # drop format 14, bad mappings
    keep = []
    for st in cmap.tables:
        if st.format == 14:
            continue
        m = st.cmap
        bad = [c for c, g in m.items() if g not in valid or c < 0]
        if bad:
            for c in bad:
                del m[c]
            changed = True
            log.add("%d mappings to non-existent glyphs removed from cmap (%d,%d)" % (len(bad), st.platformID, st.platEncID))
        if not m:
            changed = True
            continue
        if st.platformID == 3 and getattr(st, "language", 0) != 0:
            st.language = 0
            changed = True
            log.add("cmap (3,%d).language set to 0" % st.platEncID)
        if st.platformID == 0 and getattr(st, "language", 0) != 0:
            st.language = 0
            changed = True
        # format 0 / 6 cannot hold codes > 255 / gids: fontTools handles; format 4 cannot hold > 0xFFFF
        if st.format in (0, 4, 6) and any(c > 0xFFFF for c in m):
            for c in [c for c in m if c > 0xFFFF]:
                del m[c]
            changed = True
        if st.format == 0 and any(c > 0xFF for c in m):
            for c in [c for c in m if c > 0xFF]:
                del m[c]
            changed = True
        keep.append(st)
    cmap.tables = keep
    has_ms = any(st.platformID == 3 and st.platEncID in (0, 1, 10) for st in keep)
    if not has_ms:
        uni = {}
        source = None
        for st in keep:
            if st.platformID == 0 or (st.platformID == 3 and st.platEncID in (1, 10)):
                uni.update(st.cmap)
                source = "Unicode subtable (%d,%d)" % (st.platformID, st.platEncID)
        if not uni:
            for st in keep:
                if st.platformID == 1 and st.platEncID == 0:
                    for c, g in st.cmap.items():
                        if c < 256:
                            try:
                                u = ord(bytes([c]).decode("mac_roman"))
                            except Exception:  # noqa
                                continue
                            uni.setdefault(u, g)
                    source = "Macintosh Roman subtable"
        if not uni:
            # From post glyph names via the Adobe Glyph List
            for g in order:
                u = agl.toUnicode(g)
                if len(u) == 1:
                    uni.setdefault(ord(u), g)
            if uni:
                source = "glyph names (AGL)"
        if len(uni) < 2:
            # symbol fallback: sequential private use mapping
            uni = {}
            for i, g in enumerate(order[1:], 1):
                if i > 0xFF:
                    break
                uni[0xF000 + 0x20 + i - 1] = g
            st = CmapSubtable.newSubtable(4)
            st.platformID, st.platEncID, st.language = 3, 0, 0
            st.cmap = uni
            keep.append(st)
            log.add("no usable Microsoft cmap and no glyph names - synthesized symbol (3,0) cmap from glyph order")
        else:
            bmp = {c: g for c, g in uni.items() if c <= 0xFFFF}
            st = CmapSubtable.newSubtable(4)
            st.platformID, st.platEncID, st.language = 3, 1, 0
            st.cmap = bmp
            keep.append(st)
            if any(c > 0xFFFF for c in uni):
                st12 = CmapSubtable.newSubtable(12)
                st12.platformID, st12.platEncID, st12.language, st12.format, st12.reserved = 3, 10, 0, 12, 0
                st12.cmap = dict(uni)
                keep.append(st12)
            log.add("Microsoft Unicode cmap (3,1) was missing - built from %s (%d mappings)" % (source, len(bmp)))
        changed = True
    # Symbol fonts: Windows expects the (3,0) codes in F020-F0FF; add aliases if codes are in 0x20-0xFF only
    for st in keep:
        if st.platformID == 3 and st.platEncID == 0:
            m = st.cmap
            if m and all(c < 0x100 for c in m):
                for c in list(m):
                    m.setdefault(0xF000 + c, m[c])
                changed = True
                log.add("symbol cmap (3,0) extended with F0xx aliases")
    keep.sort(key=lambda s: (s.platformID, s.platEncID, getattr(s, "language", 0)))
    cmap.tables = keep
    if changed:
        tt["cmap"] = cmap
    return changed


# --------------------------------------------------------------------------
# post
# --------------------------------------------------------------------------
def fix_post(tt, raw_tables, log, num_glyphs):
    data = raw_tables.get("post")
    try:
        if data is None:
            raise ValueError("missing")
        post = tt["post"]
        if post.formatType == 2.0:
            names = post.glyphOrder if hasattr(post, "glyphOrder") else None
            if names is not None and len(names) != num_glyphs:
                raise ValueError("post glyph count %d != %d" % (len(names), num_glyphs))
        if post.formatType not in (1.0, 2.0, 2.5, 3.0):
            raise ValueError("format %r" % post.formatType)
        if post.formatType == 1.0 and num_glyphs != 258:
            raise ValueError("format 1 with %d glyphs" % num_glyphs)
        return False
    except Exception as e:  # noqa
        post = newTable("post")
        hdr = (data or b"")[:32]
        if len(hdr) >= 32:
            (_, ia, up, ut, fixed, mn, mx, mn2, mx2) = struct.unpack(">LlhhLLLLL", hdr)
            post.italicAngle = ia / 65536.0
            post.underlinePosition = up
            post.underlineThickness = ut
            post.isFixedPitch = 1 if fixed else 0
            post.minMemType42, post.maxMemType42, post.minMemType1, post.maxMemType1 = mn, mx, mn2, mx2
        else:
            post.italicAngle = 0.0
            post.underlinePosition = -100
            post.underlineThickness = 50
            post.isFixedPitch = 0
            post.minMemType42 = post.maxMemType42 = post.minMemType1 = post.maxMemType1 = 0
        post.formatType = 3.0
        tt["post"] = post
        log.add("post table invalid (%s) - replaced by format 3 (header values kept where readable; glyph names dropped)" % str(e)[:60])
        return True


# --------------------------------------------------------------------------
# post (raw pre-pass)
# --------------------------------------------------------------------------
GLYPHNAME_OK = re.compile(r"^[A-Za-z_.][A-Za-z0-9_.]{0,62}$")


def sanitize_post_raw(tables, num_glyphs, log):
    """Rewrite a format-2 post table so that glyph names are valid PostScript
    names (printable ASCII, no NUL/space, unique, <=63 chars) and the index
    array matches the glyph count.  Works on raw bytes so that fontTools'
    glyph order (derived from post) is already clean."""
    data = tables.get("post")
    if not data or len(data) < 34 or data[:4] != b"\x00\x02\x00\x00":
        return False
    from fontTools.ttLib.standardGlyphOrder import standardGlyphOrder
    n = struct.unpack(">H", data[32:34])[0]
    if 34 + 2 * n > len(data):
        n = (len(data) - 34) // 2
    idx = list(struct.unpack(">%dH" % n, data[34:34 + 2 * n]))
    pos = 34 + 2 * n
    strings = []
    truncated = False
    while pos < len(data):
        ln = data[pos]
        if pos + 1 + ln > len(data):
            truncated = True
            break
        strings.append(data[pos + 1:pos + 1 + ln])
        pos += 1 + ln
    names = []
    for i in range(num_glyphs):
        k = idx[i] if i < len(idx) else 0
        if k < 258:
            names.append(standardGlyphOrder[k])
        else:
            j = k - 258
            if j < len(strings):
                try:
                    names.append(strings[j].decode("ascii"))
                except UnicodeDecodeError:
                    names.append(strings[j].decode("latin-1"))
            else:
                names.append("")
    changed = len(idx) != num_glyphs or truncated
    seen = set()
    fixed = 0
    for i, nm in enumerate(names):
        nm2 = re.sub(r"[^A-Za-z0-9_.]", "", nm)[:63]
        if i == 0:
            nm2 = ".notdef"
        elif not GLYPHNAME_OK.match(nm2) or nm2 == ".notdef":
            nm2 = "glyph%05d" % i
        if nm2 in seen:
            base = nm2
            c = 1
            while nm2 in seen:
                nm2 = "%s.%d" % (base[:58], c)
                c += 1
        if nm2 != nm:
            fixed += 1
        seen.add(nm2)
        names[i] = nm2
    if not changed and fixed == 0:
        return False
    # rebuild format 2
    std_index = {g: i for i, g in enumerate(standardGlyphOrder)}
    extra = []
    new_idx = []
    for nm in names:
        if nm in std_index:
            new_idx.append(std_index[nm])
        else:
            new_idx.append(258 + len(extra))
            extra.append(nm)
    body = struct.pack(">H", num_glyphs) + struct.pack(">%dH" % num_glyphs, *new_idx)
    body += b"".join(bytes([len(e)]) + e.encode("ascii") for e in extra)
    tables["post"] = data[:32] + body
    msg = []
    if fixed:
        msg.append("%d invalid/duplicate glyph names renamed" % fixed)
    if len(idx) != num_glyphs:
        msg.append("index count %d corrected to %d" % (len(idx), num_glyphs))
    if truncated:
        msg.append("string data was truncated")
    log.add("post table names sanitised (%s)" % ", ".join(msg))
    return True


# --------------------------------------------------------------------------
# kern
# --------------------------------------------------------------------------
def salvage_kern(data, num_glyphs, log):
    """Parse a Microsoft 'kern' table manually, keeping only valid format-0 pairs.
    Returns new table bytes or None if nothing could be salvaged."""
    if len(data) < 4:
        return None
    version, n_tables = struct.unpack(">HH", data[:4])
    pos = 4
    if version == 1 and n_tables == 0 and len(data) >= 8:
        # Apple 32-bit header: version 0x00010000, nTables uint32
        n_tables = struct.unpack(">L", data[4:8])[0]
        pos = 8
        apple = True
    else:
        apple = False
    subtables = []
    total_pairs = 0
    kept_pairs = 0
    for i in range(min(n_tables, 64)):
        if apple:
            if pos + 8 > len(data):
                break
            length, coverage, tuple_index = struct.unpack(">LHH", data[pos:pos + 8])
            fmt = coverage & 0xFF
            hdr = 8
            cov_ms = 0x0001 if (coverage & 0x8000) == 0 else 0x0000  # horizontal unless vertical bit
        else:
            if pos + 6 > len(data):
                break
            sub_ver, length, coverage = struct.unpack(">HHH", data[pos:pos + 6])
            fmt = coverage >> 8
            hdr = 6
            cov_ms = coverage & 0xFF
        if fmt != 0:
            pos += max(length, hdr)
            continue
        p = pos + hdr
        if p + 8 > len(data):
            break
        n_pairs = struct.unpack(">H", data[p:p + 2])[0]
        p += 8
        avail = (len(data) - p) // 6
        n_use = min(n_pairs, avail)
        pairs = {}
        for j in range(n_use):
            l, r, v = struct.unpack(">HHh", data[p + 6 * j:p + 6 * j + 6])
            if l < num_glyphs and r < num_glyphs:
                pairs[(l, r)] = v
        total_pairs += n_pairs
        kept_pairs += len(pairs)
        if pairs:
            subtables.append((cov_ms if not apple else 1, pairs))
        pos = pos + max(length, hdr) if length >= hdr else p + 6 * n_use
        if n_use < n_pairs:
            break
    if not subtables:
        return None
    out = struct.pack(">HH", 0, len(subtables))
    for cov, pairs in subtables:
        items = sorted(pairs.items())
        n = len(items)
        es = int(math.floor(math.log(n, 2))) if n else 0
        sr = (2 ** es) * 6
        rs = n * 6 - sr
        body = struct.pack(">HHHH", n, sr, es, rs) + b"".join(struct.pack(">HHh", l, r, v) for (l, r), v in items)
        length = 6 + len(body)
        if length > 0xFFFF:
            # too big for a format 0 subtable - keep as many as fit
            maxn = (0xFFFF - 14) // 6
            items = items[:maxn]
            n = len(items)
            es = int(math.floor(math.log(n, 2)))
            sr = (2 ** es) * 6
            rs = n * 6 - sr
            body = struct.pack(">HHHH", n, sr, es, rs) + b"".join(struct.pack(">HHh", l, r, v) for (l, r), v in items)
            length = 6 + len(body)
        out += struct.pack(">HHH", 0, length, (cov & 0xFF) | 0x0000) + body
    if kept_pairs != total_pairs:
        log.add("kern table damaged - %d of %d kerning pairs salvaged" % (kept_pairs, total_pairs))
    else:
        log.add("kern table structure rebuilt (%d pairs kept)" % kept_pairs)
    return out


def kern_is_valid(data, num_glyphs):
    """Strict structural check of a Microsoft format-0 kern table."""
    if len(data) < 4:
        return False
    version, n_tables = struct.unpack(">HH", data[:4])
    if version != 0:
        return False
    pos = 4
    for i in range(n_tables):
        if pos + 6 > len(data):
            return False
        sub_ver, length, coverage = struct.unpack(">HHH", data[pos:pos + 6])
        fmt = coverage >> 8
        if pos + length > len(data) or length < 6:
            return False
        if fmt == 0:
            n_pairs = struct.unpack(">H", data[pos + 6:pos + 8])[0]
            if 14 + 6 * n_pairs > length:
                return False
            p = pos + 14
            prev = -1
            for j in range(n_pairs):
                l, r, v = struct.unpack(">HHh", data[p + 6 * j:p + 6 * j + 6])
                if l >= num_glyphs or r >= num_glyphs:
                    return False
                key = (l << 16) | r
                if key <= prev:
                    return False
                prev = key
        pos += length
    return True


# --------------------------------------------------------------------------
# CFF
# --------------------------------------------------------------------------
def fix_cff(tt, log):
    """Validate every CFF charstring; blank corrupt ones.  Returns (changed, fatal_error)."""
    try:
        cff_table = tt["CFF "]
        cff = cff_table.cff
        td = cff[0]
        cs = td.CharStrings
        names = list(cs.keys())
    except Exception as e:  # noqa
        return False, "CFF unparseable: %s" % str(e)[:100]
    bad = []
    from fontTools.pens.boundsPen import BoundsPen
    gs = None
    try:
        gs = tt.getGlyphSet()
    except Exception:  # noqa
        pass
    for gname in names:
        try:
            c = cs[gname]
            c.decompile()
            bp = BoundsPen(gs)
            c.draw(bp)
        except Exception:  # noqa
            bad.append(gname)
    if bad:
        from fontTools.misc.psCharStrings import T2CharString
        for gname in bad:
            old = cs[gname]
            new = T2CharString(private=getattr(old, "private", None), globalSubrs=getattr(old, "globalSubrs", None))
            new.program = ["endchar"]
            cs[gname] = new
            try:
                cs.charStrings[gname] = cs.charStringsIndex.items.index(new)
            except Exception:  # noqa
                pass
        log.add("%d of %d CFF charstrings were corrupt and blanked" % (len(bad), len(names)))
        log.glyphs_lost += len(bad)
    log.glyphs_total = len(names)
    # also make sure the CFF glyph order matches maxp
    return bool(bad), None


# --------------------------------------------------------------------------
# Hinting
# --------------------------------------------------------------------------
def strip_hinting(tt, tables, log, reason):
    """Remove TrueType hinting from a font (tables + glyph programs)."""
    for t in ("fpgm", "prep", "cvt ", "hdmx", "LTSH", "VDMX"):
        if t in tables:
            del tables[t]
            if t in tt:
                del tt[t]
    if "glyf" in tt:
        glyf = tt["glyf"]
        for gname in tt.getGlyphOrder():
            try:
                g = glyf.glyphs[gname]
                g.expand(glyf)
                if hasattr(g, "program"):
                    from fontTools.ttLib.tables.ttProgram import Program
                    g.program = Program()
            except Exception:  # noqa
                pass
        tt["glyf"] = glyf
    if "head" in tt:
        try:
            tt["head"].flags &= ~(1 << 2)  # instructions may depend on point size - cleared
            tt["head"].flags &= ~(1 << 3)
            tt["head"].flags &= ~(1 << 4)
        except Exception:  # noqa
            pass
    gasp = newTable("gasp")
    gasp.version = 1
    gasp.gaspRange = {0xFFFF: 0x000A}  # grayscale + symmetric smoothing, no gridfit
    tt["gasp"] = gasp
    tables["gasp"] = None
    log.hinting_removed = True
    log.add("TrueType hinting removed (%s); gasp set to smoothing-only" % reason)


def _clamp(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


def recalc_metrics(tt, log):
    """Recalculate maxp limits, hhea extents, OS/2 xAvgCharWidth and the head
    bbox from the (repaired) outlines, clamping to the field ranges."""
    try:
        if "glyf" in tt and "maxp" in tt:
            tt["maxp"].recalc(tt)
    except Exception as e:  # noqa
        log.add("maxp recalc failed: %s" % str(e)[:60])
    if "glyf" in tt:
        glyf = tt["glyf"]
        xmin = ymin = 32767
        xmax = ymax = -32768
        anything = False
        for gn in tt.getGlyphOrder():
            g = glyf.glyphs.get(gn)
            if g is None:
                continue
            try:
                if g.numberOfContours != 0 and hasattr(g, "xMin"):
                    xmin, ymin = min(xmin, g.xMin), min(ymin, g.yMin)
                    xmax, ymax = max(xmax, g.xMax), max(ymax, g.yMax)
                    anything = True
            except Exception:  # noqa
                pass
        if anything and "head" in tt:
            head = tt["head"]
            head.xMin, head.yMin = _clamp(xmin, -32768, 32767), _clamp(ymin, -32768, 32767)
            head.xMax, head.yMax = _clamp(xmax, -32768, 32767), _clamp(ymax, -32768, 32767)
    try:
        hhea = tt["hhea"]
        hhea.recalc(tt)
    except Exception as e:  # noqa
        log.add("hhea recalc failed: %s" % str(e)[:60])
    try:
        hhea = tt["hhea"]
        hhea.advanceWidthMax = _clamp(hhea.advanceWidthMax, 0, 65535)
        hhea.minLeftSideBearing = _clamp(hhea.minLeftSideBearing, -32768, 32767)
        hhea.minRightSideBearing = _clamp(hhea.minRightSideBearing, -32768, 32767)
        hhea.xMaxExtent = _clamp(hhea.xMaxExtent, -32768, 32767)
    except Exception:  # noqa
        pass
    try:
        os2 = tt["OS/2"]
        os2.recalcAvgCharWidth(tt)
        os2.xAvgCharWidth = _clamp(os2.xAvgCharWidth, 0, 32767)
    except Exception:  # noqa
        pass


def _walk_layout(obj, fn, seen=None):
    """Visit every otTables object below obj (depth first)."""
    if seen is None:
        seen = set()
    if id(obj) in seen:
        return
    seen.add(id(obj))
    fn(obj)
    d = getattr(obj, "__dict__", None)
    if d is None:
        return
    for k, v in list(d.items()):
        if k.startswith("_"):
            continue
        if isinstance(v, list):
            for x in v:
                if hasattr(x, "__dict__"):
                    _walk_layout(x, fn, seen)
        elif hasattr(v, "__dict__") and not isinstance(v, (str, bytes)):
            _walk_layout(v, fn, seen)


def prune_layout(tt, log):
    """Remove references to glyphs that do not exist from GSUB/GPOS/GDEF
    coverage and class definitions, so that the tables validate.  Returns
    the number of references removed.  Lookups that become empty are left in
    place (harmless)."""
    valid = set(tt.getGlyphOrder())
    counter = {"n": 0}

    def fix(o):
        if hasattr(o, "glyphs") and isinstance(o.glyphs, list):
            new = [g for g in o.glyphs if g in valid]
            if len(new) != len(o.glyphs):
                counter["n"] += len(o.glyphs) - len(new)
                o.glyphs = new
        if hasattr(o, "classDefs") and isinstance(o.classDefs, dict):
            bad = [g for g in o.classDefs if g not in valid]
            for g in bad:
                del o.classDefs[g]
            counter["n"] += len(bad)
        if hasattr(o, "mapping") and isinstance(o.mapping, dict):
            bad = [g for g in o.mapping if g not in valid or (isinstance(o.mapping[g], str) and o.mapping[g] not in valid)]
            for g in bad:
                del o.mapping[g]
            counter["n"] += len(bad)
        if hasattr(o, "alternates") and isinstance(o.alternates, dict):
            bad = [g for g in o.alternates if g not in valid]
            for g in bad:
                del o.alternates[g]
            for g, alts in list(o.alternates.items()):
                o.alternates[g] = [a for a in alts if a in valid]
            counter["n"] += len(bad)
        if hasattr(o, "ligatures") and isinstance(o.ligatures, dict):
            bad = [g for g in o.ligatures if g not in valid]
            for g in bad:
                del o.ligatures[g]
            for g, ligs in list(o.ligatures.items()):
                o.ligatures[g] = [l for l in ligs if l.LigGlyph in valid and all(c in valid for c in l.Component)]
            counter["n"] += len(bad)
        if hasattr(o, "attachPoints") and isinstance(o.attachPoints, dict):
            for g in [g for g in o.attachPoints if g not in valid]:
                del o.attachPoints[g]
        if hasattr(o, "ligCarets") and isinstance(o.ligCarets, dict):
            for g in [g for g in o.ligCarets if g not in valid]:
                del o.ligCarets[g]

    for tag in LAYOUT_TABLES:
        if tag in tt:
            tbl = tt[tag]
            tbl.ensureDecompiled() if hasattr(tbl, "ensureDecompiled") else None
            _walk_layout(tbl.table, fix)
    if counter["n"]:
        log.add("%d references to non-existent glyphs removed from GSUB/GPOS/GDEF" % counter["n"])
        # make sure the pruned tables still compile; otherwise drop them
        for tag in LAYOUT_TABLES:
            if tag in tt:
                try:
                    tt[tag].compile(tt)
                except Exception as e:  # noqa
                    del tt[tag]
                    log.add("%s no longer compiles after pruning (%s) - removed" % (tag, str(e)[:50]))
                    if tag == "GPOS":
                        log.kerning_lost = True
    return counter["n"]


# --------------------------------------------------------------------------
# main table-level pass
# --------------------------------------------------------------------------
def repair_tables(raw, log, filename_hint="", hint_check=None, strip_hints=False):
    """
    raw: RawSfnt.  Returns bytes of the rebuilt font.
    hint_check: optional callable(bytes)->bool telling whether hinted rendering
                works (FreeType); when False, hinting is stripped.
    """
    tables = dict(raw.tables)
    for note in raw.notes:
        log.add(note)
    is_cff = "CFF " in tables or "CFF2" in tables
    if "CFF2" in tables:
        log.add("CFF2 (variable OpenType) is not installable on Windows GDI as such; kept as-is")
    if not is_cff and "glyf" not in tables:
        raise ValueError("no outline table (glyf or CFF) present - cannot repair")
    if "glyf" in tables and "loca" not in tables:
        tables["loca"] = b""
        log.add("loca table missing - will be rebuilt from glyf")

    num_glyphs, cands = infer_num_glyphs(tables, log)
    if num_glyphs <= 0:
        if "glyf" in tables:
            num_glyphs = max(1, len(scan_glyf(tables["glyf"])) - 1)
            log.add("glyph count unknown - %d glyphs found by scanning glyf" % num_glyphs)
        else:
            raise ValueError("cannot determine glyph count")

    # --- head
    upem_hint = None
    fix_head(tables, log, upem_hint)
    # --- glyf/loca
    if "glyf" in tables:
        num_glyphs = fix_glyf_loca(tables, num_glyphs, log)
    # --- maxp
    fix_maxp(tables, num_glyphs, log)
    # --- hhea/hmtx
    if "hmtx" not in tables:
        tables["hmtx"] = b""
        log.add("hmtx table missing - advances will be synthesized from glyph bounds")
    fix_hhea_hmtx(tables, num_glyphs, log)
    try:
        sanitize_post_raw(tables, num_glyphs, log)
    except Exception as e:  # noqa
        log.add("post pre-pass failed (%s)" % str(e)[:60])

    # Drop known-optional tables that cannot be parsed at all
    tt = _open(tables, raw.sfnt_version)
    errs = table_errors(tt)
    dropped = []
    for tag, err in list(errs.items()):
        if tag in OPTIONAL_DROPPABLE or tag in LAYOUT_TABLES or tag in VARIATION_TABLES or tag in ("kern",):
            continue
        if tag in ("cmap", "name", "OS/2", "post", "glyf", "loca", "CFF ", "head", "hhea", "hmtx", "maxp", "fpgm", "prep", "cvt "):
            continue
        dropped.append(tag)
    for tag in dropped:
        del tables[tag]
        log.add("table %s unparseable (%s) - dropped" % (tag, errs[tag]))
    for tag in list(errs):
        if tag in OPTIONAL_DROPPABLE and tag in tables:
            del tables[tag]
            log.add("optional table %s corrupt (%s) - dropped" % (tag, errs[tag][:60]))
    for tag in list(errs):
        if tag in LAYOUT_TABLES and tag in tables:
            # OpenType layout tables: drop all three if any is broken (they cross-reference)
            for t in LAYOUT_TABLES:
                if t in tables:
                    del tables[t]
            log.add("OpenType layout table %s corrupt (%s) - GSUB/GPOS/GDEF removed (kern/ligature features lost)" % (tag, errs[tag][:60]))
            log.kerning_lost = True
            break
    for tag in list(errs):
        if tag in VARIATION_TABLES and tag in tables:
            for t in VARIATION_TABLES:
                if t in tables:
                    del tables[t]
            log.add("variation table %s corrupt (%s) - all variation tables removed; font is now a static default instance" % (tag, errs[tag][:60]))
            break
    if any(t in tables for t in VARIATION_TABLES) and not all(t in tables for t in ("fvar",)):
        for t in VARIATION_TABLES:
            tables.pop(t, None)
        log.add("incomplete variation tables removed")

    tt = _open(tables, raw.sfnt_version)
    # Glyph order: based on post if possible; fontTools handles bad post by
    # numbering.  With a format-3 post fontTools derives names from cmap, which
    # may be corrupt, so retry without cmap (fix_cmap rebuilds it from the raw
    # bytes afterwards) and finally without post.
    order = None
    try:
        order = tt.getGlyphOrder()
    except Exception:  # noqa
        cmap_raw = tables.pop("cmap", None)
        try:
            tt = _open(tables, raw.sfnt_version)
            order = tt.getGlyphOrder()
        except Exception:  # noqa
            tables.pop("post", None)
            tt = _open(tables, raw.sfnt_version)
            order = tt.getGlyphOrder()
        if cmap_raw is not None:
            tables["cmap"] = cmap_raw
    if len(order) != num_glyphs:
        log.add("glyph order length %d != %d" % (len(order), num_glyphs))

    # --- outlines
    if "glyf" in tables:
        try:
            validate_glyphs(tt, log)
        except Exception as e:  # noqa
            log.add("glyf validation failed (%s) - glyf will be rebuilt per glyph" % e)
            glyf = newTable("glyf")
            glyf.glyphs = {}
            glyf.glyphOrder = order
            g_old = tables["glyf"]
            loca = _parse_loca(tables["loca"], struct.unpack(">h", tables["head"][50:52])[0])
            bad = 0
            for i, gname in enumerate(order):
                g = Glyph(g_old[loca[i]:loca[i + 1]] if i + 1 < len(loca) else b"")
                try:
                    g.expand(glyf)
                    g.compile(glyf)
                except Exception:  # noqa
                    g = Glyph()
                    bad += 1
                glyf.glyphs[gname] = g
            tt["glyf"] = glyf
            log.glyphs_lost += bad
            log.glyphs_total = len(order)
            log.add("%d glyphs unrecoverable and replaced by empty glyphs" % bad)
    cff_fatal = None
    if "CFF " in tables:
        changed, cff_fatal = fix_cff(tt, log)
        if cff_fatal:
            log.add(cff_fatal)

    # --- name / cmap / OS/2 / post
    fix_name(tt, tables, log, filename_hint)
    fix_post(tt, tables, log, num_glyphs)
    fix_cmap(tt, tables, log, num_glyphs)
    fix_os2(tt, tables, log, name_hint=filename_stem(filename_hint))

    # --- kern
    if "kern" in tables:
        kdata = tables["kern"]
        ok = False
        try:
            k = tt["kern"]
            _ = [st.kernTable for st in k.kernTables if hasattr(st, "kernTable")]
            ok = kern_is_valid(kdata, num_glyphs) or (len(k.kernTables) > 0 and kdata[:2] == b"\0\1")
        except Exception:  # noqa
            ok = False
        if not ok:
            new = salvage_kern(kdata, num_glyphs, log)
            if new is None:
                del tables["kern"]
                if "kern" in tt:
                    del tt["kern"]
                log.add("kern table corrupt beyond salvage - removed (kerning lost)")
                log.kerning_lost = True
            else:
                tables["kern"] = new
                if "kern" in tt:
                    del tt["kern"]
                tt2 = _open({"kern": new, **{k: v for k, v in tables.items() if k in ("head", "maxp", "hhea", "hmtx", "glyf", "loca")}}, raw.sfnt_version)
                try:
                    tt2["kern"]
                    tt["kern"] = newTable("kern")
                    tt["kern"].decompile(new, tt)
                except Exception:  # noqa
                    del tables["kern"]
                    log.add("kern table could not be rebuilt - removed")
                    log.kerning_lost = True

    # --- hinting
    hint_bad = any(("table %s was truncated" % t) in raw.notes for t in HINT_TABLES)
    if "glyf" in tables and (strip_hints or hint_bad):
        strip_hinting(tt, tables, log, "hinting tables truncated" if hint_bad else "requested")
    # --- gasp sanity
    if "gasp" in tables and tables.get("gasp") is not None:
        try:
            g = tt["gasp"]
            if not g.gaspRange or max(g.gaspRange) != 0xFFFF:
                raise ValueError("no 0xFFFF range")
        except Exception as e:  # noqa
            gasp = newTable("gasp")
            gasp.version = 1
            gasp.gaspRange = {0xFFFF: 0x000F}
            tt["gasp"] = gasp
            log.add("gasp table invalid (%s) - replaced with a default" % str(e)[:40])
    # --- DSIG is invalid as soon as anything changed; drop it.
    if "DSIG" in tables:
        del tables["DSIG"]
        if "DSIG" in tt:
            del tt["DSIG"]
        log.add("stale digital signature (DSIG) removed")

    # Load every remaining table so that all of them are re-serialised by
    # fontTools (normalised padding, offsets, sizes); tables that still fail
    # are dropped when optional.
    for tag in list(tt.keys()):
        if tag == "GlyphOrder":
            continue
        try:
            tt[tag]
        except Exception as e:  # noqa
            if tag in OPTIONAL_DROPPABLE or tag in LAYOUT_TABLES or tag in VARIATION_TABLES:
                del tt[tag]
                tables.pop(tag, None)
                log.add("table %s could not be decompiled (%s) - dropped" % (tag, str(e)[:60]))
            else:
                raise
    # device-metric caches must match the glyph count
    if "LTSH" in tt:
        try:
            if len(tt["LTSH"].yPels) != num_glyphs:
                raise ValueError("LTSH has %d entries for %d glyphs" % (len(tt["LTSH"].yPels), num_glyphs))
        except Exception as e:  # noqa
            del tt["LTSH"]
            tables.pop("LTSH", None)
            log.add("%s - LTSH dropped" % str(e)[:70])
    if "hdmx" in tt:
        try:
            for ppem, rec in tt["hdmx"].hdmx.items():
                if len(rec) != num_glyphs:
                    raise ValueError("hdmx record for %d ppem has %d widths for %d glyphs" % (ppem, len(rec), num_glyphs))
        except Exception as e:  # noqa
            del tt["hdmx"]
            tables.pop("hdmx", None)
            log.add("%s - hdmx dropped" % str(e)[:70])
    # OpenType layout tables that reference glyphs outside the font
    if any(t in tt for t in LAYOUT_TABLES):
        try:
            nbad = prune_layout(tt, log)
        except Exception as e:  # noqa
            for t in LAYOUT_TABLES:
                if t in tt:
                    del tt[t]
                tables.pop(t, None)
            log.add("layout tables could not be validated (%s) - GSUB/GPOS/GDEF removed" % str(e)[:60])
            log.kerning_lost = True
    # Recalculate maxp limits / hhea / head bbox only when they were rebuilt
    out = io.BytesIO()
    recalc = any("rebuilt" in s and ("maxp" in s or "hhea" in s or "head" in s) for s in log.items) or log.glyphs_lost > 0
    tt.recalcBBoxes = False
    if recalc:
        recalc_metrics(tt, log)
    # Save: tables in tt.tables are compiled; others copied raw from the reader.
    try:
        tt.save(out)
    except ValueError as e:
        # typically "Value X does not fit in format h ..." from an inconsistent
        # hhea / OS/2 field: recalculate and clamp, then retry once.
        log.add("save failed (%s) - metrics recalculated and clamped" % str(e)[:80])
        recalc_metrics(tt, log)
        out = io.BytesIO()
        tt.save(out)
    out = out.getvalue()
    # fontTools' writer already aligns/sorts and computes checksums, but we pass
    # through build_sfnt for a uniform result (sfntVersion fix included).
    from .sfnt_raw import load_raw
    kind, fonts, notes = load_raw(out)
    final = {k: v for k, v in fonts[0].tables.items()}
    if hint_check is not None and "glyf" in final and not log.hinting_removed and any(t in final for t in HINT_TABLES):
        try:
            if not hint_check(build_sfnt(final, fonts[0].sfnt_version)):
                tt3 = TTFont(io.BytesIO(build_sfnt(final, fonts[0].sfnt_version)), recalcBBoxes=False, recalcTimestamp=False)
                strip_hinting(tt3, final, log, "hinting programs fail to execute")
                for k in [k for k, v in final.items() if v is None]:
                    final.pop(k)
                o3 = io.BytesIO()
                tt3.save(o3)
                kind, fonts, notes = load_raw(o3.getvalue())
                final = dict(fonts[0].tables)
        except Exception as e:  # noqa
            log.add("hinting check failed to run: %s" % e)
    return build_sfnt(final, fonts[0].sfnt_version)


def full_recompile(data, log, drop_bad=True):
    """Strategy: decompile every table with fontTools and write the font back
    (recalculating bounding boxes, maxp limits, hhea extents).  Tables that do
    not decompile are dropped if optional."""
    tt = TTFont(io.BytesIO(data), lazy=False, recalcBBoxes=True, recalcTimestamp=False)
    bad = table_errors(tt)
    for tag, err in bad.items():
        if tag in ("cmap", "head", "hhea", "hmtx", "maxp", "name", "OS/2", "post", "glyf", "loca", "CFF "):
            raise ValueError("required table %s broken: %s" % (tag, err))
        del tt[tag]
        log.add("table %s dropped during full recompile (%s)" % (tag, err[:60]))
    if "glyf" in tt:
        validate_glyphs(tt, log)
    out = io.BytesIO()
    tt.save(out)
    log.add("font fully decompiled and recompiled with fontTools (bboxes/limits recalculated)")
    return out.getvalue()


def salvage_rebuild(data, log, filename_hint=""):
    """
    Last resort: build a brand-new font from whatever glyphs, metrics and names
    can be read.  Uses fontTools FontBuilder.  Output is marked partial.
    """
    from fontTools.fontBuilder import FontBuilder
    from fontTools.pens.ttGlyphPen import TTGlyphPen
    from fontTools.pens.t2CharStringPen import T2CharStringPen
    from fontTools.pens.boundsPen import BoundsPen
    from .sfnt_raw import load_raw

    kind, fonts, notes = load_raw(data)
    raw = fonts[0]
    tables = dict(raw.tables)
    upem = 1000
    head = tables.get("head", b"")
    if len(head) >= 20:
        u = struct.unpack(">H", head[18:20])[0]
        if 16 <= u <= 16384:
            upem = u
    tt = None
    try:
        tt = TTFont(io.BytesIO(build_sfnt(tables, raw.sfnt_version)), lazy=True, recalcBBoxes=False)
    except Exception:  # noqa
        pass
    glyphs = {}
    advances = {}
    order = []
    is_cff = "CFF " in tables
    if is_cff:
        try:
            cff = tt["CFF "].cff
            cs = cff[0].CharStrings
            gs = tt.getGlyphSet()
            for gname in cs.keys():
                try:
                    pen = T2CharStringPen(None, gs)
                    gs[gname].draw(pen)
                    glyphs[gname] = pen.getCharString()
                    advances[gname] = (int(gs[gname].width), 0)
                    order.append(gname)
                except Exception:  # noqa
                    continue
        except Exception as e:  # noqa
            raise ValueError("CFF salvage failed: %s" % e)
    else:
        glyf = tables.get("glyf", b"")
        num = 0
        try:
            num = len(tt.getGlyphOrder())
        except Exception:  # noqa
            pass
        loca = scan_glyf(glyf)
        if len(loca) - 1 < num * 0.5 and "loca" in tables:
            for f in (0, 1):
                vals = _parse_loca(tables["loca"], f)
                if _loca_valid(vals, len(glyf)):
                    loca = vals
                    break
        names = []
        try:
            names = tt.getGlyphOrder()
        except Exception:  # noqa
            pass
        from fontTools.ttLib.tables._g_l_y_f import table__g_l_y_f
        gtab = table__g_l_y_f()
        gtab.glyphs = {}
        gtab.glyphOrder = []
        raw_glyphs = {}
        for i in range(len(loca) - 1):
            gname = names[i] if i < len(names) else "glyph%05d" % i
            g = Glyph(glyf[loca[i]:loca[i + 1]])
            try:
                g.expand(gtab)
            except Exception:  # noqa
                g = Glyph()
            raw_glyphs[gname] = g
            gtab.glyphs[gname] = g
            gtab.glyphOrder.append(gname)
            order.append(gname)
        # decompose composites into simple glyphs so we don't depend on glyph ids
        gs_tmp = {}
        from fontTools.pens.recordingPen import DecomposingRecordingPen
        class _GS(dict):
            pass
        gset = _GS()
        for gname, g in raw_glyphs.items():
            gset[gname] = g
        for gname, g in raw_glyphs.items():
            pen = TTGlyphPen(None)
            try:
                g.draw(pen, gtab)
                glyphs[gname] = pen.glyph()
            except Exception:  # noqa
                glyphs[gname] = TTGlyphPen(None).glyph()
        # advances
        hm = {}
        try:
            hm = tt["hmtx"].metrics
        except Exception:  # noqa
            pass
        for gname in order:
            if gname in hm:
                advances[gname] = hm[gname]
            else:
                bp = BoundsPen(None)
                try:
                    glyphs[gname].draw(bp, gtab)
                except Exception:  # noqa
                    pass
                advances[gname] = ((int(bp.bounds[2]) + 20) if bp.bounds else int(upem * 0.5), int(bp.bounds[0]) if bp.bounds else 0)
    if not order:
        raise ValueError("no glyphs could be salvaged")
    if ".notdef" not in order:
        order.insert(0, ".notdef")
        if is_cff:
            pen = T2CharStringPen(upem // 2, None)
            glyphs[".notdef"] = pen.getCharString()
        else:
            glyphs[".notdef"] = TTGlyphPen(None).glyph()
        advances[".notdef"] = (upem // 2, 0)
    # names
    fam = sub = full = ps = None
    try:
        nm = tt["name"]
        fam = clean_text(nm.getDebugName(1) or "")
        sub = clean_text(nm.getDebugName(2) or "")
        full = clean_text(nm.getDebugName(4) or "")
        ps = clean_text(nm.getDebugName(6) or "")
    except Exception:  # noqa
        pass
    fam = fam or filename_stem(filename_hint)
    sub = sub or "Regular"
    full = full or (fam if sub == "Regular" else fam + " " + sub)
    ps = ps or ps_name_from(fam.replace(" ", "") + ("" if sub == "Regular" else "-" + sub.replace(" ", "")))
    # cmap
    cmap = {}
    try:
        cmap = {c: g for c, g in (tt["cmap"].getBestCmap() or {}).items() if g in glyphs}
    except Exception:  # noqa
        pass
    if not cmap:
        for g in order:
            u = agl.toUnicode(g)
            if len(u) == 1:
                cmap.setdefault(ord(u), g)
    if not cmap:
        for i, g in enumerate(order[1:]):
            if i > 0xDF:
                break
            cmap[0xF020 + i] = g
    fb = FontBuilder(upem, isTTF=not is_cff)
    fb.setupGlyphOrder(order)
    fb.setupCharacterMap(cmap)
    if is_cff:
        fb.setupCFF(ps, {"FullName": full, "FamilyName": fam}, glyphs, {})
    else:
        fb.setupGlyf(glyphs)
    fb.setupHorizontalMetrics(advances)
    asc, desc = int(upem * 0.8), -int(upem * 0.2)
    try:
        hh = tt["hhea"]
        asc, desc = hh.ascent, hh.descent
    except Exception:  # noqa
        pass
    fb.setupHorizontalHeader(ascent=asc, descent=desc)
    fb.setupNameTable({"familyName": fam, "styleName": sub, "fullName": full, "psName": ps,
                       "uniqueFontIdentifier": "%s:%s" % (fam, full), "version": "Version 1.000"})
    fb.setupOS2(sTypoAscender=asc, sTypoDescender=desc, usWinAscent=max(asc, 0), usWinDescent=max(-desc, 0))
    fb.setupPost()
    out = io.BytesIO()
    fb.save(out)
    log.add("font rebuilt from scratch from %d salvaged glyphs (hinting, kerning, OpenType layout and most metadata lost)" % len(order))
    log.glyphs_total = max(log.glyphs_total, len(order))
    log.kerning_lost = True
    log.hinting_removed = True
    return out.getvalue()
