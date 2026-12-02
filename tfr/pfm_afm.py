"""
AFM and PFM metrics files for Type 1 fonts: parse, validate, repair, generate.

Everything that is valid in an existing file is kept; only invalid values are
corrected.  Kerning is merged from whatever source exists (AFM KPX, PFM pair
table) and the font's own metrics are used to fill missing data.
"""
import io
import re
import struct
import unicodedata

from fontTools import agl

from .sfnt_tables import RepairLog, clean_text  # noqa: F401

# --------------------------------------------------------------------------
# glyph / encoding helpers
# --------------------------------------------------------------------------
_ALIASES = {
    "nbspace": "space", "nonbreakingspace": "space", "uni00A0": "space",
    "sfthyphen": "hyphen", "softhyphen": "hyphen", "uni00AD": "hyphen",
    "mu": "mu", "micro": "mu", "uni00B5": "mu",
    "Delta": "Delta", "increment": "Delta", "Omega": "Omega", "Ohm": "Omega",
    "fraction": "fraction", "divisionslash": "fraction",
    "periodcentered": "periodcentered", "middot": "periodcentered",
    "minus": "minus", "hyphenminus": "hyphen",
    "quoteright": "quoteright", "quotesingle": "quotesingle", "grave": "grave",
}


def cp1252_glyph_names():
    """code (32..255) -> list of candidate glyph names (Windows ANSI)."""
    out = {}
    for code in range(32, 256):
        try:
            ch = bytes([code]).decode("cp1252")
        except UnicodeDecodeError:
            continue
        u = ord(ch)
        cands = []
        if u in agl.UV2AGL:
            cands.append(agl.UV2AGL[u])
        cands.append("uni%04X" % u)
        cands.append("u%04X" % u)
        if code == 0xA0:
            cands += ["nbspace", "nonbreakingspace", "space"]
        if code == 0xAD:
            cands += ["sfthyphen", "softhyphen", "hyphen"]
        if code == 0xB5:
            cands += ["mu", "micro"]
        if code == 0x27:
            cands += ["quotesingle", "quoteright"]
        if code == 0x60:
            cands += ["grave", "quoteleft"]
        if code == 0x2D:
            cands += ["hyphen", "minus"]
        out[code] = cands
    return out


CP1252 = cp1252_glyph_names()


def _ascii(s, n=None):
    if isinstance(s, bytes):
        s = s.decode("latin-1")
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if 32 <= ord(c) < 127)
    return s[:n] if n else s


# --------------------------------------------------------------------------
# Type 1 font information (from cleartext + FreeType)
# --------------------------------------------------------------------------
class T1Info(object):
    def __init__(self):
        self.fontname = "Unknown"
        self.fullname = None
        self.familyname = None
        self.weight = "Regular"
        self.italic_angle = 0.0
        self.fixed_pitch = False
        self.underline_pos = -100
        self.underline_thick = 50
        self.bbox = None            # (llx, lly, urx, ury)
        self.notice = ""
        self.version = "001.000"
        self.encoding = {}          # code -> glyph name (built-in)
        self.standard_encoding = False
        self.upem = 1000
        self.glyphs = {}            # name -> (width, (llx, lly, urx, ury))
        self.ascender = None
        self.descender = None
        self.cap_height = None
        self.x_height = None
        self.std_hw = None
        self.std_vw = None
        self.blue_values = None

    @property
    def family(self):
        return self.familyname or self.fullname or self.fontname.split("-")[0]

    @property
    def full(self):
        return self.fullname or self.fontname.replace("-", " ")


def _ps_string(m):
    if not m:
        return None
    s = m.group(1)
    s = re.sub(rb"\\([()\\])", rb"\1", s)
    return clean_text(s.decode("latin-1")).strip()


def t1_info(clear, plain, font_bytes=None):
    """Extract FontInfo / encoding from the cleartext and per-glyph metrics via FreeType."""
    inf = T1Info()
    m = re.search(rb"/FontName\s*/([^\s/{}\[\]()<>]+)", clear)
    if m:
        inf.fontname = m.group(1).decode("latin-1")
    inf.fullname = _ps_string(re.search(rb"/FullName\s*\(((?:[^()\\]|\\.)*)\)", clear))
    inf.familyname = _ps_string(re.search(rb"/FamilyName\s*\(((?:[^()\\]|\\.)*)\)", clear))
    w = _ps_string(re.search(rb"/Weight\s*\(((?:[^()\\]|\\.)*)\)", clear))
    if w:
        inf.weight = w
    m = re.search(rb"/ItalicAngle\s+(-?[\d.]+)", clear)
    if m:
        try:
            inf.italic_angle = float(m.group(1))
        except ValueError:
            pass
    m = re.search(rb"/isFixedPitch\s+(true|false)", clear)
    if m:
        inf.fixed_pitch = m.group(1) == b"true"
    m = re.search(rb"/UnderlinePosition\s+(-?\d+)", clear)
    if m:
        inf.underline_pos = int(m.group(1))
    m = re.search(rb"/UnderlineThickness\s+(-?\d+)", clear)
    if m:
        inf.underline_thick = int(m.group(1))
    m = re.search(rb"/FontBBox\s*[\[{]\s*(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)\s+(-?[\d.]+)", clear)
    if m:
        try:
            inf.bbox = tuple(int(float(x)) for x in m.groups())
        except ValueError:
            pass
    n = _ps_string(re.search(rb"/Notice\s*\(((?:[^()\\]|\\.)*)\)", clear))
    if n:
        inf.notice = n
    v = _ps_string(re.search(rb"/version\s*\(((?:[^()\\]|\\.)*)\)", clear))
    if v:
        inf.version = v
    m = re.search(rb"/FontMatrix\s*\[\s*(-?[\d.eE+-]+)", clear)
    if m:
        try:
            sc = float(m.group(1))
            if sc > 0:
                inf.upem = int(round(1.0 / sc))
        except ValueError:
            pass
    if re.search(rb"/Encoding\s+StandardEncoding\s+def", clear):
        inf.standard_encoding = True
        from fontTools.encodings.StandardEncoding import StandardEncoding
        inf.encoding = {i: n for i, n in enumerate(StandardEncoding) if n != ".notdef"}
    else:
        for mm in re.finditer(rb"dup\s+(\d+)\s*/([^\s/{}\[\]()<>]+)\s+put", clear):
            c = int(mm.group(1))
            if 0 <= c < 256:
                inf.encoding[c] = mm.group(2).decode("latin-1")
    if plain:
        m = re.search(rb"/BlueValues\s*\[([^\]]*)\]", plain)
        if m:
            try:
                inf.blue_values = [int(x) for x in m.group(1).split()]
            except ValueError:
                pass
        m = re.search(rb"/StdHW\s*\[\s*(-?[\d.]+)", plain)
        if m:
            inf.std_hw = float(m.group(1))
        m = re.search(rb"/StdVW\s*\[\s*(-?[\d.]+)", plain)
        if m:
            inf.std_vw = float(m.group(1))
    if font_bytes is not None:
        _glyph_metrics_freetype(inf, font_bytes)
    return inf


def _glyph_metrics_freetype(inf, font_bytes):
    try:
        import freetype
    except ImportError:
        return
    try:
        face = freetype.Face(io.BytesIO(font_bytes))
    except Exception:  # noqa
        return
    inf.upem = face.units_per_EM or inf.upem
    for i in range(face.num_glyphs):
        try:
            name = face.get_glyph_name(i).decode("latin-1")
            face.load_glyph(i, freetype.FT_LOAD_NO_SCALE | freetype.FT_LOAD_NO_HINTING | freetype.FT_LOAD_IGNORE_TRANSFORM)
            m = face.glyph.metrics
            if m.width == 0 and m.height == 0:
                bb = (0, 0, 0, 0)
            else:
                bb = (m.horiBearingX, m.horiBearingY - m.height, m.horiBearingX + m.width, m.horiBearingY)
            inf.glyphs[name] = (m.horiAdvance, bb)
        except Exception:  # noqa
            continue
    if inf.bbox is None and inf.glyphs:
        inf.bbox = (min(g[1][0] for g in inf.glyphs.values()), min(g[1][1] for g in inf.glyphs.values()),
                    max(g[1][2] for g in inf.glyphs.values()), max(g[1][3] for g in inf.glyphs.values()))
    if inf.bbox is None:
        inf.bbox = (0, -200, 1000, 800)

    def top(n):
        g = inf.glyphs.get(n)
        return g[1][3] if g and g[1] != (0, 0, 0, 0) else None

    def bottom(n):
        g = inf.glyphs.get(n)
        return g[1][1] if g and g[1] != (0, 0, 0, 0) else None

    inf.cap_height = top("H") or top("I") or top("E") or top("T")
    inf.x_height = top("x") or top("z") or top("v")
    inf.ascender = top("d") or top("b") or top("h") or top("l") or inf.cap_height
    inf.descender = bottom("p") or bottom("q") or bottom("g") or bottom("y")
    if inf.ascender is None:
        inf.ascender = inf.bbox[3]
    if inf.descender is None:
        inf.descender = inf.bbox[1]


def resolve_code(inf, code, charset):
    """Glyph name for a Windows char code under the given charset, or None."""
    if charset == 2 or not CP1252:
        return inf.encoding.get(code) if inf.encoding.get(code) in inf.glyphs else None
    for cand in CP1252.get(code, []):
        if cand in inf.glyphs:
            return cand
    # fall back to the font's own encoding for the same code (Latin fonts usually agree)
    n = inf.encoding.get(code)
    if n in inf.glyphs and code < 128:
        return n
    return None


def choose_charset(inf):
    """0 (ANSI) when the font covers the basic Latin set with standard names, else 2 (Symbol)."""
    if inf.standard_encoding:
        return 0
    hits = sum(1 for c in range(0x41, 0x7B) if resolve_code(inf, c, 0))
    return 0 if hits >= 40 else 2


# --------------------------------------------------------------------------
# AFM
# --------------------------------------------------------------------------
class AFMData(object):
    def __init__(self):
        self.header = []        # list of (key, value-string) in order
        self.chars = []         # list of dict(code, width, name, bbox, ligs)
        self.kern = []          # list of (left, right, value)
        self.composites = []    # raw lines kept
        self.comments = []
        self.notes = []

    def get(self, key, default=None):
        for k, v in self.header:
            if k == key:
                return v
        return default

    def set(self, key, value):
        for i, (k, v) in enumerate(self.header):
            if k == key:
                self.header[i] = (k, value)
                return
        self.header.append((key, value))


_AFM_HEADER_KEYS = ["FontName", "FullName", "FamilyName", "Weight", "ItalicAngle", "IsFixedPitch", "FontBBox",
                    "UnderlinePosition", "UnderlineThickness", "Version", "Notice", "EncodingScheme",
                    "CapHeight", "XHeight", "Ascender", "Descender", "StdHW", "StdVW", "CharacterSet",
                    "Characters", "IsBaseFont", "MappingScheme", "EscChar", "VVector", "IsFixedV", "Comment",
                    "MetricsSets", "Weight", "Descender"]


def parse_afm(data):
    """Tolerant AFM parser.  Returns AFMData (notes describe what was wrong)."""
    a = AFMData()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        text = data.decode("latin-1")
    text = text.replace("\x00", "")
    lines = text.splitlines()
    section = "header"
    if not lines or not lines[0].startswith("StartFontMetrics"):
        a.notes.append("missing StartFontMetrics line")
    declared_chars = declared_kern = None
    saw_end = False
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        key = line.split(None, 1)[0]
        rest = line[len(key):].strip()
        if key == "StartFontMetrics":
            continue
        if key == "EndFontMetrics":
            saw_end = True
            break
        if key == "StartCharMetrics":
            section = "chars"
            try:
                declared_chars = int(rest)
            except ValueError:
                declared_chars = None
            continue
        if key == "EndCharMetrics":
            section = "header"
            continue
        if key in ("StartKernData", "EndKernData", "EndKernPairs", "StartTrackKern", "EndTrackKern", "StartComposites_END"):
            if key == "EndKernPairs":
                section = "header"
            continue
        if key == "StartKernPairs" or key == "StartKernPairs0":
            section = "kern"
            try:
                declared_kern = int(rest)
            except ValueError:
                declared_kern = None
            continue
        if key == "StartComposites":
            section = "composites"
            continue
        if key == "EndComposites":
            section = "header"
            continue
        if section == "chars":
            ch = _parse_afm_char(line)
            if ch is None:
                a.notes.append("unparseable char metric line dropped: %r" % line[:50])
            else:
                a.chars.append(ch)
        elif section == "kern":
            parts = line.split()
            if len(parts) >= 4 and parts[0] in ("KPX", "KP", "KPH", "KPY"):
                try:
                    a.kern.append((parts[1], parts[2], int(float(parts[3]))))
                except ValueError:
                    a.notes.append("bad kern line dropped: %r" % line[:50])
            elif parts and parts[0] == "TrackKern":
                continue
            else:
                a.notes.append("bad kern line dropped: %r" % line[:50])
        elif section == "composites":
            if line.startswith("CC "):
                a.composites.append(line)
        else:
            if key == "Comment":
                a.comments.append(rest)
            elif re.match(r"^[A-Za-z]+$", key):
                a.header.append((key, rest))
            else:
                a.notes.append("unknown header line dropped: %r" % line[:50])
    if not saw_end:
        a.notes.append("EndFontMetrics missing (file truncated?)")
    if declared_chars is not None and declared_chars != len(a.chars):
        a.notes.append("StartCharMetrics count %d != %d entries" % (declared_chars, len(a.chars)))
    if declared_kern is not None and declared_kern != len(a.kern):
        a.notes.append("StartKernPairs count %d != %d entries" % (declared_kern, len(a.kern)))
    return a


def _parse_afm_char(line):
    ch = {"code": -1, "width": None, "name": None, "bbox": None, "ligs": []}
    for field in line.split(";"):
        p = field.split()
        if not p:
            continue
        try:
            if p[0] in ("C", "CH") and len(p) > 1:
                ch["code"] = int(p[1], 16) if p[0] == "CH" else int(p[1])
            elif p[0] in ("WX", "W0X") and len(p) > 1:
                ch["width"] = int(float(p[1]))
            elif p[0] == "N" and len(p) > 1:
                ch["name"] = p[1]
            elif p[0] == "B" and len(p) > 4:
                ch["bbox"] = tuple(int(float(x)) for x in p[1:5])
            elif p[0] == "L" and len(p) > 2:
                ch["ligs"].append((p[1], p[2]))
        except ValueError:
            return None
    if ch["name"] is None or ch["width"] is None:
        return None
    return ch


def write_afm(a):
    out = ["StartFontMetrics 2.0"]
    for c in a.comments:
        out.append("Comment %s" % c)
    seen = set()
    for k, v in a.header:
        if k in seen:
            continue
        seen.add(k)
        out.append("%s %s" % (k, v) if v != "" else k)
    out.append("StartCharMetrics %d" % len(a.chars))
    for ch in a.chars:
        s = "C %d ; WX %d ; N %s ;" % (ch["code"], ch["width"], ch["name"])
        if ch.get("bbox"):
            s += " B %d %d %d %d ;" % ch["bbox"]
        for l1, l2 in ch.get("ligs", []):
            s += " L %s %s ;" % (l1, l2)
        out.append(s)
    out.append("EndCharMetrics")
    if a.kern:
        out.append("StartKernData")
        out.append("StartKernPairs %d" % len(a.kern))
        for l, r, v in a.kern:
            out.append("KPX %s %s %d" % (l, r, v))
        out.append("EndKernPairs")
        out.append("EndKernData")
    if a.composites:
        out.append("StartComposites %d" % len(a.composites))
        out.extend(a.composites)
        out.append("EndComposites")
    out.append("EndFontMetrics")
    return ("\n".join(out) + "\n").encode("latin-1", "replace")


def generate_afm(inf):
    """Build AFMData from a T1Info (font-derived metrics)."""
    a = AFMData()
    a.header = [
        ("FontName", inf.fontname), ("FullName", inf.full), ("FamilyName", inf.family), ("Weight", inf.weight),
        ("ItalicAngle", "%g" % inf.italic_angle), ("IsFixedPitch", "true" if inf.fixed_pitch else "false"),
        ("FontBBox", "%d %d %d %d" % tuple(inf.bbox)), ("UnderlinePosition", str(inf.underline_pos)),
        ("UnderlineThickness", str(inf.underline_thick)), ("Version", inf.version),
        ("Notice", _ascii(inf.notice)),
        ("EncodingScheme", "AdobeStandardEncoding" if inf.standard_encoding else "FontSpecific"),
    ]
    if inf.cap_height is not None:
        a.header.append(("CapHeight", str(inf.cap_height)))
    if inf.x_height is not None:
        a.header.append(("XHeight", str(inf.x_height)))
    if inf.ascender is not None:
        a.header.append(("Ascender", str(inf.ascender)))
    if inf.descender is not None:
        a.header.append(("Descender", str(inf.descender)))
    if inf.std_hw is not None:
        a.header.append(("StdHW", "%g" % inf.std_hw))
    if inf.std_vw is not None:
        a.header.append(("StdVW", "%g" % inf.std_vw))
    name_to_code = {}
    for c, n in sorted(inf.encoding.items()):
        name_to_code.setdefault(n, c)
    encoded = [(name_to_code[n], n) for n in inf.glyphs if n in name_to_code]
    unencoded = [(-1, n) for n in inf.glyphs if n not in name_to_code]
    for code, n in sorted(encoded) + sorted(unencoded, key=lambda t: t[1]):
        w, bb = inf.glyphs[n]
        a.chars.append({"code": code, "width": w, "name": n, "bbox": bb, "ligs": []})
    return a


def repair_afm(data, inf, log, kern_from_pfm=None):
    """Repair an existing AFM against the font.  Returns bytes."""
    a = parse_afm(data)
    for n in a.notes[:8]:
        log.add("AFM: " + n)
    if len(a.notes) > 8:
        log.add("AFM: ... %d more problems" % (len(a.notes) - 8))
    if not a.chars and not a.header:
        log.add("AFM unusable - regenerated from the font")
        a = generate_afm(inf)
    # header sanity
    if not a.get("FontName"):
        a.set("FontName", inf.fontname)
        log.add("AFM FontName missing - set from font")
    elif a.get("FontName") != inf.fontname:
        log.add("AFM FontName '%s' differs from font '%s' - set to the font's name" % (a.get("FontName"), inf.fontname))
        a.set("FontName", inf.fontname)
    for k, v in (("FullName", inf.full), ("FamilyName", inf.family), ("Weight", inf.weight)):
        if not a.get(k):
            a.set(k, v)
    bb = a.get("FontBBox")
    try:
        vals = [int(float(x)) for x in bb.split()]
        if len(vals) != 4 or vals[0] > vals[2] or vals[1] > vals[3]:
            raise ValueError
    except Exception:  # noqa
        a.set("FontBBox", "%d %d %d %d" % tuple(inf.bbox))
        log.add("AFM FontBBox invalid - set from font")
    # char metrics: keep existing, verify names exist, add missing glyphs
    have = {}
    kept = []
    dropped = 0
    for ch in a.chars:
        if ch["name"] not in inf.glyphs and inf.glyphs:
            dropped += 1
            continue
        if ch["name"] in have:
            continue
        g = inf.glyphs.get(ch["name"])
        if g and ch["bbox"] is None:
            ch["bbox"] = g[1]
        if g and ch["width"] != g[0] and g[0] > 0 and abs(ch["width"] - g[0]) > 0:
            # trust the font's charstring width (that is what Windows renders with)
            ch["width"] = g[0]
            have.setdefault("_wfix", 0)
        have[ch["name"]] = ch
        kept.append(ch)
    if dropped:
        log.add("AFM: %d char metrics for glyphs not in the font removed" % dropped)
    wfix = have.pop("_wfix", None)
    if wfix is not None:
        log.add("AFM: advance widths that disagreed with the font's charstrings corrected")
    missing = [n for n in inf.glyphs if n not in have]
    if missing:
        name_to_code = {}
        for c, n in sorted(inf.encoding.items()):
            name_to_code.setdefault(n, c)
        for n in missing:
            w, bbx = inf.glyphs[n]
            kept.append({"code": name_to_code.get(n, -1), "width": w, "name": n, "bbox": bbx, "ligs": []})
        log.add("AFM: %d glyphs missing from char metrics added" % len(missing))
    a.chars = kept
    # kerning
    valid = set(inf.glyphs) if inf.glyphs else None
    k2 = [(l, r, v) for l, r, v in a.kern if valid is None or (l in valid and r in valid)]
    if len(k2) != len(a.kern):
        log.add("AFM: %d kern pairs referencing missing glyphs removed" % (len(a.kern) - len(k2)))
    a.kern = k2
    if not a.kern and kern_from_pfm:
        a.kern = kern_from_pfm
        log.add("AFM had no kerning - %d pairs merged from the PFM" % len(kern_from_pfm))
    return write_afm(a)


# --------------------------------------------------------------------------
# PFM
# --------------------------------------------------------------------------
PFM_HEADER = "<HI60sHHHHHHHBBBHBHHBHHBBBBHIIII"      # 117 bytes
PFM_EXT = "<HIIIIIII"                              # 30 bytes
PFM_ETM = "<26h"                                   # 52 bytes


class PFMData(object):
    def __init__(self):
        self.version = 0x100
        self.copyright = b""
        self.type = 0x81
        self.points = 10
        self.vres = 300
        self.hres = 300
        self.ascent = 0
        self.int_leading = 0
        self.ext_leading = 0
        self.italic = 0
        self.underline = 0
        self.strikeout = 0
        self.weight = 400
        self.charset = 0
        self.pix_width = 0
        self.pix_height = 0
        self.pitch_family = 0x11
        self.avg_width = 0
        self.max_width = 0
        self.first_char = 32
        self.last_char = 255
        self.default_char = 117
        self.break_char = 0
        self.device = b"PostScript"
        self.face = b""
        self.driver = b""
        self.etm = [52, 240, 0, 1000, 3, 1000, 1000] + [0] * 19
        self.extents = []        # widths for first_char..last_char
        self.kern = []           # (code1, code2, amount)
        self.notes = []


def parse_pfm(data):
    p = PFMData()
    if len(data) < 117 + 30:
        raise ValueError("PFM shorter than its fixed header (%d bytes)" % len(data))
    f = struct.unpack(PFM_HEADER, data[:117])
    (p.version, size, p.copyright, p.type, p.points, p.vres, p.hres, p.ascent, p.int_leading, p.ext_leading,
     p.italic, p.underline, p.strikeout, p.weight, p.charset, p.pix_width, p.pix_height, p.pitch_family,
     p.avg_width, p.max_width, p.first_char, p.last_char, p.default_char, p.break_char, width_bytes,
     dev_off, face_off, bits_ptr, bits_off) = f
    if size != len(data):
        p.notes.append("dfSize %d != file size %d" % (size, len(data)))
    (size_fields, etm_off, ext_off, orig_off, kern_off, track_off, drv_off, reserved) = struct.unpack(PFM_EXT, data[117:147])
    if size_fields != 30:
        p.notes.append("dfSizeFields %d (expected 30)" % size_fields)

    def cstr(off):
        if off <= 0 or off >= len(data):
            return None
        e = data.find(b"\0", off)
        return data[off:e if e >= 0 else len(data)]

    d = cstr(dev_off)
    if d is None:
        p.notes.append("device name missing")
    else:
        p.device = d
    fc = cstr(face_off)
    if fc is None:
        p.notes.append("face name missing")
    else:
        p.face = fc
    dr = cstr(drv_off)
    if dr is None:
        p.notes.append("driver info (PostScript name) missing")
    else:
        p.driver = dr
    if etm_off and etm_off + 52 <= len(data):
        p.etm = list(struct.unpack(PFM_ETM, data[etm_off:etm_off + 52]))
    else:
        p.notes.append("extended text metrics missing/out of range")
    n = p.last_char - p.first_char + 1
    if p.last_char < p.first_char:
        p.notes.append("dfLastChar < dfFirstChar")
        n = 0
    if ext_off and n > 0:
        avail = max(0, (len(data) - ext_off) // 2)
        cnt = min(n, avail)
        p.extents = list(struct.unpack("<%dH" % cnt, data[ext_off:ext_off + 2 * cnt]))
        if cnt < n:
            p.notes.append("extent table truncated (%d of %d widths)" % (cnt, n))
    elif n > 0:
        p.notes.append("extent table missing")
    if kern_off:
        if kern_off + 2 <= len(data):
            nk = struct.unpack("<H", data[kern_off:kern_off + 2])[0]
            avail = (len(data) - kern_off - 2) // 4
            if nk > avail:
                p.notes.append("kern pair count %d exceeds file (room for %d)" % (nk, avail))
                nk = avail
            for i in range(nk):
                a, b, v = struct.unpack("<BBh", data[kern_off + 2 + 4 * i:kern_off + 6 + 4 * i])
                p.kern.append((a, b, v))
        else:
            p.notes.append("kern table offset beyond EOF")
    if track_off:
        p.notes.append("track kern table present (ignored)")
    return p


def _cu16(v):
    try:
        v = int(v)
    except Exception:
        v = 0
    return max(0, min(65535, v))


def _ci16(v):
    try:
        v = int(v)
    except Exception:
        v = 0
    return max(-32768, min(32767, v))


def build_pfm(p):
    """Serialise PFMData; offsets are recomputed."""
    dev = p.device + b"\0"
    face = p.face + b"\0"
    drv = p.driver + b"\0"
    etm_off = 147
    dev_off = etm_off + 52
    face_off = dev_off + len(dev)
    drv_off = face_off + len(face)
    ext_off = drv_off + len(drv)
    n = p.last_char - p.first_char + 1
    ext = [_cu16(v) for v in list(p.extents[:n]) + [0] * max(0, n - len(p.extents))]
    kern_off = ext_off + 2 * n
    kern_blob = b""
    if p.kern:
        kern_blob = struct.pack("<H", len(p.kern)) + b"".join(struct.pack("<BBh", a, b, v) for a, b, v in p.kern)
    else:
        kern_off = 0
    total = ext_off + 2 * n + len(kern_blob)
    etm = [_ci16(v) for v in list(p.etm) + [0] * (26 - len(p.etm))]
    etm[0] = 52
    etm[24] = len(p.kern)
    for a in ("points", "vres", "hres", "ascent", "int_leading", "ext_leading", "weight", "pix_width",
              "pix_height", "avg_width", "max_width"):
        setattr(p, a, _cu16(getattr(p, a)))
    for a in ("italic", "underline", "strikeout", "charset", "pitch_family", "first_char", "last_char",
              "default_char", "break_char"):
        setattr(p, a, max(0, min(255, int(getattr(p, a) or 0))))
    if p.avg_width > p.max_width:
        p.max_width = p.avg_width
    p.kern = [(a, b, _ci16(v)) for a, b, v in p.kern if 0 <= a <= 255 and 0 <= b <= 255]
    hdr = struct.pack(PFM_HEADER, p.version, total, p.copyright[:60].ljust(60, b"\0"), p.type, p.points, p.vres, p.hres,
                      p.ascent, p.int_leading, p.ext_leading, p.italic, p.underline, p.strikeout, p.weight, p.charset,
                      p.pix_width, p.pix_height, p.pitch_family, p.avg_width, p.max_width, p.first_char, p.last_char,
                      p.default_char, p.break_char, 0, dev_off, face_off, 0, 0)
    ext_hdr = struct.pack(PFM_EXT, 30, etm_off, ext_off, 0, kern_off, 0, drv_off, 0)
    body = hdr + ext_hdr + struct.pack(PFM_ETM, *etm[:26]) + dev + face + drv + struct.pack("<%dH" % n, *ext) + kern_blob
    assert len(body) == total
    return body


def _weight_from_name(w):
    w = (w or "").lower()
    if "black" in w or "heavy" in w or "ultra" in w:
        return 900
    if "extrabold" in w or "extra bold" in w:
        return 800
    if "bold" in w or "demi" in w:
        return 700
    if "semi" in w or "medium" in w:
        return 500 if "medium" in w else 600
    if "light" in w or "thin" in w:
        return 300
    return 400


def _family_bits(inf):
    name = (inf.fontname + " " + (inf.fullname or "")).lower()
    if inf.fixed_pitch:
        return 0x30  # FF_MODERN
    if "script" in name or "brush" in name or "hand" in name:
        return 0x40
    if "sans" in name or "grotesk" in name or "gothic" in name or "helvetica" in name or "arial" in name:
        return 0x20
    return 0x10  # FF_ROMAN


def _kern_names_to_codes(kern_names, inf, charset):
    name_to_code = {}
    for code in range(32, 256):
        n = resolve_code(inf, code, charset)
        if n and n not in name_to_code:
            name_to_code[n] = code
    out = []
    for l, r, v in kern_names:
        if l in name_to_code and r in name_to_code and -32768 <= v <= 32767 and v != 0:
            out.append((name_to_code[l], name_to_code[r], v))
    return out


def _kern_codes_to_names(kern_codes, inf, charset):
    out = []
    for a, b, v in kern_codes:
        l, r = resolve_code(inf, a, charset), resolve_code(inf, b, charset)
        if l and r:
            out.append((l, r, v))
    return out


def generate_pfm(inf, kern_names=None, charset=None):
    """Build a PFM from font metrics (+ optional AFM-style kerning by glyph name)."""
    p = PFMData()
    if charset is None:
        charset = choose_charset(inf)
    p.charset = charset
    p.copyright = _ascii(inf.notice, 60).encode("ascii")
    p.ascent = max(0, inf.bbox[3])
    p.int_leading = max(0, (inf.bbox[3] - inf.bbox[1]) - inf.upem)
    p.pix_height = inf.bbox[3] - inf.bbox[1]
    p.italic = 1 if inf.italic_angle != 0 or "italic" in (inf.fullname or inf.fontname).lower() or "oblique" in (inf.fullname or inf.fontname).lower() else 0
    p.weight = _weight_from_name(inf.weight if inf.weight not in ("Regular", "Normal", "Book", "Roman") else inf.fontname)
    p.pitch_family = _family_bits(inf) | (0 if inf.fixed_pitch else 1)
    p.first_char, p.last_char = 32, 255
    p.default_char = 117  # 0x95 (bullet) - 32, as written by Adobe tools
    p.break_char = 0
    p.face = _ascii(inf.family).encode("ascii") or b"Font"
    p.driver = inf.fontname.encode("ascii", "replace")
    widths = []
    for code in range(32, 256):
        n = resolve_code(inf, code, charset)
        widths.append(inf.glyphs[n][0] if n else 0)
    p.extents = widths
    nz = [w for w in widths if w > 0]
    p.max_width = max(nz) if nz else 0
    xw = inf.glyphs.get("x")
    p.avg_width = xw[0] if xw else (sum(nz) // len(nz) if nz else 0)
    etm = [52, 240, 0, 1000, 3, 1000, 1000,
           inf.cap_height or inf.bbox[3], inf.x_height or (inf.cap_height or inf.bbox[3]) // 2,
           inf.ascender or inf.bbox[3], abs(inf.descender or inf.bbox[1]),
           int(round(inf.italic_angle * 10)) if inf.italic_angle else 0,
           -500, 250, 500, 500,
           abs(inf.underline_pos), max(1, inf.underline_thick),
           abs(inf.underline_pos), abs(inf.underline_pos) + 2 * max(1, inf.underline_thick), max(1, inf.underline_thick), max(1, inf.underline_thick),
           (inf.x_height or 500) // 2, max(1, inf.underline_thick), 0, 0]
    p.etm = [max(-32768, min(32767, int(v))) for v in etm]
    if kern_names:
        p.kern = _kern_names_to_codes(kern_names, inf, charset)
    return p


def repair_pfm(data, inf, log, kern_names=None):
    """Repair an existing PFM.  Returns (bytes, kern_pairs_by_name)."""
    try:
        p = parse_pfm(data)
    except Exception as e:  # noqa
        log.add("PFM unreadable (%s) - regenerated from the font" % e)
        p = generate_pfm(inf, kern_names)
        return build_pfm(p), _kern_codes_to_names(p.kern, inf, p.charset)
    for n in p.notes:
        log.add("PFM: " + n)
    if p.version != 0x100:
        log.add("PFM dfVersion 0x%x corrected to 0x100" % p.version)
        p.version = 0x100
    if p.type & 0x80 == 0 or p.type not in (0x81, 0x80, 0x01):
        log.add("PFM dfType 0x%x corrected to 0x81 (vector/PostScript)" % p.type)
        p.type = 0x81
    elif p.type != 0x81:
        p.type = 0x81
    if p.points not in (10, 12):
        log.add("PFM dfPoints %d corrected to 10" % p.points)
        p.points = 10
    if p.vres != 300 or p.hres != 300:
        log.add("PFM resolution %dx%d corrected to 300x300" % (p.hres, p.vres))
        p.vres = p.hres = 300
    if p.charset not in (0, 2, 255):
        cs = choose_charset(inf)
        log.add("PFM dfCharSet %d invalid - set to %d" % (p.charset, cs))
        p.charset = cs
    if p.device != b"PostScript":
        log.add("PFM device name %r corrected to 'PostScript'" % p.device)
        p.device = b"PostScript"
    if not p.face:
        p.face = _ascii(inf.family).encode("ascii") or b"Font"
        log.add("PFM face name set to %r" % p.face)
    if not p.driver or p.driver.decode("latin-1") != inf.fontname:
        if p.driver:
            log.add("PFM driver-info PostScript name %r differs from font's %r - corrected" % (p.driver, inf.fontname))
        else:
            log.add("PFM driver-info (PostScript name) missing - set")
        p.driver = inf.fontname.encode("ascii", "replace")
    if p.weight not in range(100, 1000, 100):
        log.add("PFM dfWeight %d invalid - set to 400" % p.weight)
        p.weight = 400
    if p.italic not in (0, 1):
        p.italic = 1 if p.italic else 0
    if p.last_char < p.first_char or p.first_char > 32 or p.last_char < 126:
        log.add("PFM char range %d..%d invalid - set to 32..255 (widths from font)" % (p.first_char, p.last_char))
        p.first_char, p.last_char = 32, 255
        p.extents = []
    n = p.last_char - p.first_char + 1
    # extents: fill missing/zero entries from font; keep existing non-zero values
    filled = 0
    ext = list(p.extents) + [0] * max(0, n - len(p.extents))
    if inf.glyphs:
        for i in range(n):
            code = p.first_char + i
            nm = resolve_code(inf, code, p.charset)
            fw = inf.glyphs[nm][0] if nm else None
            if fw is not None and ext[i] != fw:
                if ext[i] == 0 or abs(ext[i] - fw) > 2:
                    ext[i] = fw
                    filled += 1
    if filled:
        log.add("PFM: %d extent-table widths corrected from the font's charstrings" % filled)
    p.extents = ext
    nz = [w for w in ext if w > 0]
    mx = max(nz) if nz else 0
    if p.max_width != mx and nz:
        log.add("PFM dfMaxWidth %d corrected to %d" % (p.max_width, mx))
        p.max_width = mx
    if p.avg_width > p.max_width or p.avg_width == 0:
        xw = inf.glyphs.get("x")
        p.avg_width = xw[0] if xw else (sum(nz) // len(nz) if nz else 0)
        log.add("PFM dfAvgWidth invalid - recalculated (%d)" % p.avg_width)
    if p.ascent == 0 or p.ascent > 4 * inf.upem:
        p.ascent = max(0, inf.bbox[3])
        log.add("PFM dfAscent invalid - set to %d" % p.ascent)
    # ETM
    etm = list(p.etm) + [0] * (26 - len(p.etm))
    if etm[0] != 52:
        etm[0] = 52
        log.add("PFM etmSize corrected to 52")
    if etm[1] <= 0:
        etm[1] = 240
        log.add("PFM etmPointSize corrected to 240 (12 pt)")
    if etm[3] <= 0:
        etm[3] = 1000
    if etm[5] <= 0:
        etm[5] = 1000
    if etm[6] <= 0:
        etm[6] = 1000
    p.etm = etm
    # kerning: validate pairs
    good = [(a, b, v) for a, b, v in p.kern if p.first_char <= a <= p.last_char and p.first_char <= b <= p.last_char and v != 0 and abs(v) < 4 * inf.upem]
    if len(good) != len(p.kern):
        log.add("PFM: %d invalid kern pairs removed (%d kept)" % (len(p.kern) - len(good), len(good)))
    p.kern = good
    if kern_names and (not p.kern or len(p.kern) < len(kern_names) // 2):
        merged = _kern_names_to_codes(kern_names, inf, p.charset)
        if len(merged) > len(p.kern):
            log.add("PFM kerning rebuilt from AFM (%d pairs, previously %d)" % (len(merged), len(p.kern)))
            p.kern = merged
    if len(p.kern) > 65535:
        p.kern = p.kern[:65535]
    return build_pfm(p), _kern_codes_to_names(p.kern, inf, p.charset)


def pfm_kern_by_name(data, inf):
    try:
        p = parse_pfm(data)
    except Exception:  # noqa
        return []
    return _kern_codes_to_names(p.kern, inf, p.charset if p.charset in (0, 2) else 0)


def validate_pfm(data):
    """Structural check from Windows' point of view.  Returns list of problems."""
    probs = []
    try:
        p = parse_pfm(data)
    except Exception as e:  # noqa
        return ["unreadable: %s" % e]
    probs.extend(p.notes)
    if p.version != 0x100:
        probs.append("dfVersion")
    if p.type != 0x81:
        probs.append("dfType")
    if p.device != b"PostScript":
        probs.append("device")
    if not p.face:
        probs.append("face")
    if not p.driver:
        probs.append("driver")
    n = p.last_char - p.first_char + 1
    if len(p.extents) < n:
        probs.append("extents")
    if p.etm[0] != 52:
        probs.append("etmSize")
    return probs


def validate_afm(data, inf=None):
    a = parse_afm(data)
    probs = list(a.notes)
    if not a.chars:
        probs.append("no char metrics")
    if not a.get("FontName"):
        probs.append("no FontName")
    return probs
