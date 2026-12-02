"""
Validation of finished font files.

Each validator returns a `Check` (name, ok, detail).  `validate_sfnt` runs the
battery that emulates what Windows demands of a TrueType / OpenType font:

  * fontTools: every table decompiles and the font round-trips,
  * Windows structural rules (alignment, checksums, required tables, OS/2,
    Microsoft name records, Microsoft cmap subtables, head/hhea/maxp/post
    consistency, loca bounds, glyph count agreement),
  * FreeType: the face opens and every glyph outline loads (plus a hinted load
    of a sample of glyphs so that broken fpgm/prep/cvt programs are detected),
  * OTS (OpenType Sanitizer) accepts the font,
  * FontForge opens it (advisory),
  * on Windows only: GDI AddFontResourceExW(FR_PRIVATE) and GDI+
    PrivateFontCollection actually accept the file.
"""
import ctypes
import io
import logging
import os
import struct
import sys
import tempfile

from fontTools.ttLib import TTFont, TTCollection

from . import external
from .sfnt_raw import structural_problems, load_raw, SfntError

logging.getLogger("fontTools").setLevel(logging.CRITICAL)
IS_WINDOWS = sys.platform.startswith("win")


class Check(object):
    __slots__ = ("name", "ok", "detail", "required")

    def __init__(self, name, ok, detail="", required=True):
        self.name = name
        self.ok = ok
        self.detail = detail
        self.required = required

    def __repr__(self):
        return "%s=%s%s" % (self.name, "PASS" if self.ok else ("FAIL" if self.ok is False else "n/a"),
                            (" (%s)" % self.detail[:80]) if self.detail and not self.ok else "")


class Verdict(object):
    def __init__(self, checks):
        self.checks = checks

    @property
    def ok(self):
        return all(c.ok for c in self.checks if c.required and c.ok is not None)

    @property
    def score(self):
        return sum(1 for c in self.checks if c.ok) + sum(0.5 for c in self.checks if c.ok and not c.required)

    def failed(self):
        return [c for c in self.checks if c.required and c.ok is False]

    def summary(self):
        return " ".join("%s:%s" % (c.name, "ok" if c.ok else ("FAIL" if c.ok is False else "skip")) for c in self.checks)

    def details(self):
        return "; ".join("%s: %s" % (c.name, c.detail) for c in self.checks if c.ok is False and c.detail)


# --------------------------------------------------------------------------
# fontTools
# --------------------------------------------------------------------------
def check_fonttools(data):
    try:
        if data[:4] == b"ttcf":
            coll = TTCollection(io.BytesIO(data), lazy=False)
            fonts = coll.fonts
        else:
            fonts = [TTFont(io.BytesIO(data), lazy=False, recalcBBoxes=False, recalcTimestamp=False)]
        for tt in fonts:
            for tag in tt.keys():
                if tag == "GlyphOrder":
                    continue
                tt[tag]
            if "glyf" in tt:
                glyf = tt["glyf"]
                for gn in tt.getGlyphOrder():
                    g = glyf[gn]
                    if g.isComposite():
                        for c in g.components:
                            if c.glyphName not in glyf.glyphs:
                                return Check("fontTools", False, "composite %s references missing glyph %s" % (gn, c.glyphName))
            out = io.BytesIO()
            tt.save(out)
        return Check("fontTools", True)
    except Exception as e:  # noqa
        return Check("fontTools", False, "%s: %s" % (type(e).__name__, str(e)[:160]))


# --------------------------------------------------------------------------
# Windows rules
# --------------------------------------------------------------------------
def windows_rule_problems(data):
    probs = list(structural_problems(data))
    try:
        if data[:4] == b"ttcf":
            fonts = TTCollection(io.BytesIO(data), lazy=True).fonts
        else:
            fonts = [TTFont(io.BytesIO(data), lazy=True, recalcBBoxes=False)]
    except Exception as e:  # noqa
        probs.append("cannot open: %s" % e)
        return probs
    for tt in fonts:
        tags = set(tt.keys())
        try:
            head = tt["head"]
            if head.magicNumber != 0x5F0F3CF5:
                probs.append("head.magicNumber")
            if not (16 <= head.unitsPerEm <= 16384):
                probs.append("head.unitsPerEm %d" % head.unitsPerEm)
            if head.indexToLocFormat not in (0, 1):
                probs.append("head.indexToLocFormat")
        except Exception as e:  # noqa
            probs.append("head: %s" % e)
            continue
        try:
            maxp = tt["maxp"]
            ng = maxp.numGlyphs
            if ng == 0:
                probs.append("maxp.numGlyphs is 0")
        except Exception as e:  # noqa
            probs.append("maxp: %s" % e)
            continue
        try:
            hhea = tt["hhea"]
            if not (1 <= hhea.numberOfHMetrics <= ng):
                probs.append("hhea.numberOfHMetrics %d out of range" % hhea.numberOfHMetrics)
            hm = tt["hmtx"]
            if len(hm.metrics) != ng:
                probs.append("hmtx has %d entries for %d glyphs" % (len(hm.metrics), ng))
        except Exception as e:  # noqa
            probs.append("hhea/hmtx: %s" % e)
        if "OS/2" not in tags:
            probs.append("OS/2 missing")
        else:
            try:
                os2 = tt["OS/2"]
                if os2.version > 5:
                    probs.append("OS/2.version %d" % os2.version)
                if not (1 <= os2.usWeightClass <= 1000):
                    probs.append("OS/2.usWeightClass %d" % os2.usWeightClass)
                if not (1 <= os2.usWidthClass <= 9):
                    probs.append("OS/2.usWidthClass %d" % os2.usWidthClass)
            except Exception as e:  # noqa
                probs.append("OS/2: %s" % e)
        try:
            name = tt["name"]
            win = {}
            for r in name.names:
                if r.platformID == 3 and r.platEncID in (0, 1, 10):
                    try:
                        s = r.toUnicode()
                    except Exception:  # noqa
                        probs.append("name record %d undecodable" % r.nameID)
                        continue
                    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in s):
                        probs.append("name id %d contains control characters" % r.nameID)
                    win.setdefault(r.nameID, s)
            for nid in (1, 2, 4):
                if not win.get(nid, "").strip():
                    probs.append("Windows name id %d missing/empty" % nid)
            if 6 in win:
                ps = win[6]
                if len(ps) > 63 or any(ord(ch) < 33 or ord(ch) > 126 for ch in ps):
                    probs.append("PostScript name invalid")
        except Exception as e:  # noqa
            probs.append("name: %s" % e)
        try:
            cmap = tt["cmap"]
            ms = [t for t in cmap.tables if t.platformID == 3 and t.platEncID in (0, 1, 10)]
            if not ms:
                probs.append("no Microsoft cmap subtable (3,0)/(3,1)/(3,10)")
            else:
                if not any(t.cmap for t in ms):
                    probs.append("Microsoft cmap subtable empty")
                # GDI wants name records in the same (3,x) encoding as the cmap it will use:
                # a font whose only Microsoft cmap is the (3,0) symbol table must carry (3,0)
                # name records (measured on Windows 10: AddFontResourceEx returns 0 otherwise).
                encs = set(t.platEncID for t in ms)
                if 0 in encs and not (encs & {1, 10}):
                    try:
                        if not any(r.platformID == 3 and r.platEncID == 0 and r.nameID in (1, 4)
                                   for r in tt["name"].names):
                            probs.append("symbol font: cmap (3,0) present but no (3,0) name records (GDI rejects this)")
                    except Exception:  # noqa
                        pass
            go = set(tt.getGlyphOrder())
            for t in cmap.tables:
                for c, g in t.cmap.items():
                    if g not in go:
                        probs.append("cmap (%d,%d) maps to missing glyph" % (t.platformID, t.platEncID))
                        break
        except Exception as e:  # noqa
            probs.append("cmap: %s" % e)
        try:
            post = tt["post"]
            if post.formatType not in (1.0, 2.0, 2.5, 3.0):
                probs.append("post.formatType %r" % post.formatType)
        except Exception as e:  # noqa
            probs.append("post: %s" % e)
        if "glyf" in tags:
            try:
                loca = tt["loca"]
                locs = list(loca.locations) if hasattr(loca, "locations") else list(loca)
                if len(locs) != ng + 1:
                    probs.append("loca has %d entries, expected %d" % (len(locs), ng + 1))
                glyf_len = tt.reader.tables["glyf"].length if hasattr(tt.reader, "tables") else None
                prev = 0
                for v in locs:
                    if v < prev:
                        probs.append("loca offsets not monotonic")
                        break
                    prev = v
                if glyf_len is not None and locs and locs[-1] > glyf_len:
                    probs.append("loca points beyond glyf")
            except Exception as e:  # noqa
                probs.append("loca: %s" % e)
        if "CFF " in tags:
            try:
                cff = tt["CFF "].cff
                if len(cff[0].CharStrings) != ng:
                    probs.append("CFF charstring count %d != maxp %d" % (len(cff[0].CharStrings), ng))
            except Exception as e:  # noqa
                probs.append("CFF: %s" % e)
    return probs


def check_windows_rules(data):
    probs = windows_rule_problems(data)
    # dedupe
    seen = []
    for p in probs:
        if p not in seen:
            seen.append(p)
    return Check("WinRules", not seen, "; ".join(seen)[:300])


# --------------------------------------------------------------------------
# FreeType
# --------------------------------------------------------------------------
def _freetype():
    try:
        import freetype
        return freetype
    except Exception:  # noqa
        return None


def check_freetype(data, hinted_sample=48, max_glyphs=None):
    ft = _freetype()
    if ft is None:
        return Check("FreeType", None, "freetype-py not installed", required=False)
    try:
        face = ft.Face(io.BytesIO(data))
    except Exception as e:  # noqa
        return Check("FreeType", False, "open: %s" % str(e)[:120])
    try:
        n = face.num_glyphs
        if n <= 0:
            return Check("FreeType", False, "no glyphs")
        bad = 0
        first_err = ""
        flags = ft.FT_LOAD_NO_SCALE | ft.FT_LOAD_NO_HINTING | ft.FT_LOAD_NO_BITMAP
        limit = n if max_glyphs is None else min(n, max_glyphs)
        for i in range(limit):
            try:
                face.load_glyph(i, flags)
            except Exception as e:  # noqa
                bad += 1
                if not first_err:
                    first_err = "glyph %d: %s" % (i, str(e)[:60])
        # hinted load of a sample (catches broken bytecode programs)
        hint_bad = 0
        if face.is_scalable:
            try:
                face.set_char_size(12 * 64, 0, 96, 96)
                step = max(1, n // hinted_sample)
                for i in range(0, n, step):
                    try:
                        face.load_glyph(i, ft.FT_LOAD_DEFAULT | ft.FT_LOAD_NO_AUTOHINT | ft.FT_LOAD_TARGET_MONO)
                    except Exception as e:  # noqa
                        hint_bad += 1
                        if not first_err:
                            first_err = "hinted glyph %d: %s" % (i, str(e)[:60])
            except Exception as e:  # noqa
                hint_bad += 1
                first_err = first_err or "set_char_size: %s" % str(e)[:60]
        else:
            # bitmap fonts (FNT): select a strike and load a sample
            try:
                if face.num_fixed_sizes > 0:
                    face.select_size(0)
                    for i in range(0, n, max(1, n // 32)):
                        face.load_glyph(i, ft.FT_LOAD_DEFAULT)
            except Exception as e:  # noqa
                hint_bad += 1
                first_err = first_err or str(e)[:80]
        ok = bad == 0 and hint_bad == 0
        detail = ("%d/%d glyphs failed to load; %s" % (bad, n, first_err)) if bad else (("hinted load failed: %s" % first_err) if hint_bad else "")
        return Check("FreeType", ok, detail)
    except Exception as e:  # noqa
        return Check("FreeType", False, str(e)[:120])


def freetype_hinting_ok(data):
    """True if hinted glyph loading works (used to decide whether to strip hints)."""
    ft = _freetype()
    if ft is None:
        return True
    try:
        face = ft.Face(io.BytesIO(data))
        face.set_char_size(12 * 64, 0, 96, 96)
        n = face.num_glyphs
        step = max(1, n // 64)
        for i in range(0, n, step):
            face.load_glyph(i, ft.FT_LOAD_DEFAULT | ft.FT_LOAD_NO_AUTOHINT | ft.FT_LOAD_TARGET_MONO)
        for sz in (8, 10, 16, 24):
            face.set_char_size(sz * 64, 0, 96, 96)
            for i in range(0, min(n, 40)):
                face.load_glyph(i, ft.FT_LOAD_DEFAULT | ft.FT_LOAD_NO_AUTOHINT | ft.FT_LOAD_TARGET_MONO)
        return True
    except Exception:  # noqa
        return False


def freetype_glyph_count(data):
    ft = _freetype()
    if ft is None:
        return None
    try:
        return ft.Face(io.BytesIO(data)).num_glyphs
    except Exception:  # noqa
        return None


# --------------------------------------------------------------------------
# OTS / FontForge
# --------------------------------------------------------------------------
def check_ots(data):
    ok, out, msg = external.ots_sanitize(data)
    if ok is None:
        return Check("OTS", None, msg, required=False)
    errs = [l for l in msg.splitlines() if l.startswith("ERROR")]
    return Check("OTS", ok, "; ".join(errs)[:200] if not ok else "")


def check_fontforge(path):
    if not external.fontforge_available():
        return Check("FontForge", None, "not available", required=False)
    r = external.fontforge_validate(path)
    if "error" in r:
        return Check("FontForge", False, r["error"][:200], required=False)
    return Check("FontForge", True, "%d glyphs" % r.get("glyphs", 0), required=False)


# --------------------------------------------------------------------------
# Windows GDI / GDI+ (only on Windows)
# --------------------------------------------------------------------------
FR_PRIVATE = 0x10
FR_NOT_ENUM = 0x20


def check_windows_gdi(path):
    """Real test: does GDI accept the font file?  path may be 'x.pfm|x.pfb' for Type 1."""
    if not IS_WINDOWS:
        return Check("WinGDI", None, "not on Windows", required=False)
    try:
        gdi32 = ctypes.windll.gdi32
        gdi32.AddFontResourceExW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_void_p]
        gdi32.AddFontResourceExW.restype = ctypes.c_int
        gdi32.RemoveFontResourceExW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_void_p]
        ctypes.set_last_error(0)
        n = gdi32.AddFontResourceExW(path, FR_PRIVATE | FR_NOT_ENUM, None)
        if n > 0:
            gdi32.RemoveFontResourceExW(path, FR_PRIVATE | FR_NOT_ENUM, None)
            return Check("WinGDI", True, "%d face(s)" % n)
        err = ctypes.get_last_error() or ctypes.windll.kernel32.GetLastError()
        # second opinion: the classic (non-Ex) call, which is what older installers use
        gdi32.AddFontResourceW.argtypes = [ctypes.c_wchar_p]
        gdi32.AddFontResourceW.restype = ctypes.c_int
        gdi32.RemoveFontResourceW.argtypes = [ctypes.c_wchar_p]
        n2 = gdi32.AddFontResourceW(path)
        if n2 > 0:
            gdi32.RemoveFontResourceW(path)
            return Check("WinGDI", True, "%d face(s) (AddFontResourceW; the Ex/private call returned 0)" % n2)
        return Check("WinGDI", False, "AddFontResourceEx returned 0 (GetLastError=%d)" % err)
    except Exception as e:  # noqa
        return Check("WinGDI", None, "ctypes failure: %s" % e, required=False)


class _GdiplusStartupInput(ctypes.Structure):
    _fields_ = [("GdiplusVersion", ctypes.c_uint32), ("DebugEventCallback", ctypes.c_void_p),
                ("SuppressBackgroundThread", ctypes.c_int), ("SuppressExternalCodecs", ctypes.c_int)]


def check_windows_gdiplus(path):
    """GDI+ PrivateFontCollection.AddFontFile - what .NET System.Drawing does."""
    if not IS_WINDOWS:
        return Check("WinGDI+", None, "not on Windows", required=False)
    if not path.lower().endswith((".ttf", ".otf", ".ttc", ".otc")):
        return Check("WinGDI+", None, "GDI+ only supports TrueType/OpenType", required=False)
    try:
        gp = ctypes.windll.gdiplus
        token = ctypes.c_ulong()
        inp = _GdiplusStartupInput(1, None, 0, 0)
        if gp.GdiplusStartup(ctypes.byref(token), ctypes.byref(inp), None) != 0:
            return Check("WinGDI+", None, "GdiplusStartup failed", required=False)
        coll = ctypes.c_void_p()
        st = gp.GdipNewPrivateFontCollection(ctypes.byref(coll))
        if st != 0:
            return Check("WinGDI+", None, "GdipNewPrivateFontCollection=%d" % st, required=False)
        st = gp.GdipPrivateAddFontFile(coll, ctypes.c_wchar_p(path))
        cnt = ctypes.c_int(0)
        if st == 0:
            gp.GdipGetFontCollectionFamilyCount(coll, ctypes.byref(cnt))
        gp.GdipDeletePrivateFontCollection(ctypes.byref(coll))
        gp.GdiplusShutdown(token)
        if st == 0 and cnt.value > 0:
            return Check("WinGDI+", True, "%d families" % cnt.value)
        return Check("WinGDI+", False, "GdipPrivateAddFontFile status %d, families %d" % (st, cnt.value))
    except Exception as e:  # noqa
        return Check("WinGDI+", None, "ctypes failure: %s" % e, required=False)


# --------------------------------------------------------------------------
# Battery for sfnt fonts
# --------------------------------------------------------------------------
def validate_sfnt(data, path_for_tools=None, use_ots=True, use_fontforge=True, ext=".ttf"):
    checks = [check_fonttools(data), check_windows_rules(data), check_freetype(data)]
    if use_ots:
        checks.append(check_ots(data))
    tmp = None
    path = path_for_tools
    if (use_fontforge and external.fontforge_available()) or IS_WINDOWS:
        if path is None:
            fd, tmp = tempfile.mkstemp(suffix=ext, prefix="tfr_val_")
            os.close(fd)
            with open(tmp, "wb") as f:
                f.write(data)
            path = tmp
    try:
        if use_fontforge:
            checks.append(check_fontforge(path))
        if IS_WINDOWS:
            checks.append(check_windows_gdi(path))
            checks.append(check_windows_gdiplus(path))
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except Exception:  # noqa
                pass
    return Verdict(checks)


def quick_sfnt_ok(data):
    """Cheap required-only checks (no external tools) used between strategies."""
    v = Verdict([check_fonttools(data), check_windows_rules(data), check_freetype(data)])
    return v
