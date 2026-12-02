"""Per-file repair pipeline: detection, sanity pre-check, escalation chain."""
import io
import math
import os
import re
import shutil
import tempfile
import traceback

from . import sfnt_raw, sfnt_tables, validate, external, type1, pfm_afm, fon, hinting
from .sfnt_tables import RepairLog

STATUS_OK = "ok"
STATUS_REPAIRED = "repaired"
STATUS_PARTIAL = "partial"
STATUS_UNRECOVERABLE = "unrecoverable"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"

SFNT_EXTS = {"ttf", "otf", "ttc", "otc"}
NOT_INSTALLABLE = {"woff": "WOFF web font", "woff2": "WOFF2 web font", "eot": "Embedded OpenType (IE only)",
                   "dfont": "Mac dfont (resource fork)", "fot": "Windows font-resource stub (no outlines)"}


class Result(object):
    def __init__(self, src):
        self.src = src
        self.format = "unknown"
        self.status = STATUS_FAILED
        self.methods = []
        self.notes = []
        self.glyphs_total = 0
        self.glyphs_kept = 0
        self.outputs = []      # (relative output name, bytes)
        self.companions = []   # same, for afm/pfm
        self.verification = ""
        self.error = ""
        self.hinting = ""

    def method(self, m):
        self.methods.append(m)

    def as_row(self):
        return {
            "file": self.src, "format": self.format, "status": self.status,
            "glyphs_kept": self.glyphs_kept, "glyphs_total": self.glyphs_total,
            "methods": " > ".join(self.methods), "verification": self.verification, "hinting": self.hinting,
            "notes": " | ".join(self.notes)[:4000], "error": self.error[:1000],
            "outputs": "; ".join(n for n, _ in self.outputs + self.companions),
        }


# --------------------------------------------------------------------------
# detection
# --------------------------------------------------------------------------
def detect_format(data, filename=""):
    """Return canonical format key: ttf otf ttc pfb pfa afm pfm fon fnt woff woff2 eot dfont unknown."""
    ext = os.path.splitext(filename)[1].lower().lstrip(".")
    head = data[:4]
    if head in (b"\0\1\0\0", b"true"):
        return "ttf"
    if head == b"OTTO":
        return "otf"
    if head == b"ttcf":
        return "ttc"
    if head == b"wOFF":
        return "woff"
    if head == b"wOF2":
        return "woff2"
    if data[:2] == b"\x80\x01":
        return "pfb"
    if data[:2] == b"%!" or data[:14] == b"%!PS-AdobeFont" or data[:11] == b"%!FontType1":
        return "pfa"
    if data[:16].lstrip().startswith(b"StartFontMetrics"):
        return "afm"
    if data[:2] == b"MZ":
        return "fon"
    if len(data) > 120 and data[:2] in (b"\x00\x02", b"\x00\x03") and ext in ("fnt", "fon"):
        return "fnt"
    if len(data) > 140 and data[:2] == b"\x00\x01" and ext == "pfm":
        return "pfm"
    if len(data) > 36 and data[34:36] == b"LP" and ext == "eot":
        return "eot"
    if len(data) > 140 and ext == "pfm":
        return "pfm"
    if ext in ("dfont",):
        return "dfont"
    # Type 1 without proper header?
    if b"eexec" in data[:4096] and b"/FontType" in data[:4096]:
        return "pfa"
    if ext in ("ttf", "otf", "ttc", "otc", "pfb", "afm", "fon", "fnt", "woff", "woff2", "eot"):
        return ext if ext != "otc" else "ttc"
    return "unknown"


def entropy(data):
    if not data:
        return 0.0
    counts = [0] * 256
    for b in data:
        counts[b] += 1
    n = float(len(data))
    return -sum((c / n) * math.log(c / n, 2) for c in counts if c)


def sanity_precheck(data, filename=""):
    """Return reason string if the file is hopeless, else None."""
    if len(data) < 64:
        return "file is only %d bytes - no font structure can fit" % len(data)
    sample = data[:65536]
    if sample.count(b"\0") == len(sample) and data.count(b"\0") == len(data):
        return "file consists entirely of zero bytes"
    if len(set(data[:4096])) == 1:
        return "file is a single repeated byte value"
    magic = data[:4]
    foreign = {b"MSCF": "Microsoft cabinet archive", b"PK\x03\x04": "ZIP archive", b"Rar!": "RAR archive",
               b"\x7fELF": "ELF executable", b"%PDF": "PDF document", b"\x89PNG": "PNG image",
               b"GIF8": "GIF image", b"\xff\xd8\xff\xe0": "JPEG image", b"7z\xbc\xaf": "7-Zip archive",
               b"\x1f\x8b\x08\x00": "gzip archive"}
    for m, desc in foreign.items():
        if data.startswith(m):
            return "not a font: %s" % desc
    fmt = detect_format(data, filename)
    if fmt == "unknown":
        e = entropy(sample)
        tags = sum(1 for t in (b"glyf", b"loca", b"cmap", b"head", b"hhea", b"name", b"CFF ", b"maxp", b"post")
                   if t in data)
        if e > 7.5 and tags < 2 and b"eexec" not in data and b"StartFontMetrics" not in data:
            return "random/high-entropy data (%.2f bits/byte) with no recognisable font structure" % e
        if tags < 2 and b"eexec" not in data and b"StartFontMetrics" not in data and data[:2] != b"MZ":
            return "no recognisable font structure (no sfnt tables, no Type 1 markers, no NE header)"
    return None


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------
def _ft_glyph_checker_factory(font_bytes):
    import freetype
    face = freetype.Face(io.BytesIO(font_bytes))
    names = {}
    for i in range(face.num_glyphs):
        try:
            names[face.get_glyph_name(i).decode("latin-1")] = i
        except Exception:  # noqa
            pass

    def check(name):
        idx = names.get(name)
        if idx is None:
            return True  # unknown to FreeType - leave decision to structural check
        try:
            face.load_glyph(idx, freetype.FT_LOAD_NO_SCALE | freetype.FT_LOAD_NO_HINTING)
            return True
        except Exception:  # noqa
            return False
    return check


def _write_tmp(data, ext):
    fd, p = tempfile.mkstemp(suffix=ext, prefix="tfr_")
    os.close(fd)
    with open(p, "wb") as f:
        f.write(data)
    return p


def _unlink(p):
    try:
        os.unlink(p)
    except Exception:  # noqa
        pass


class Options(object):
    def __init__(self, use_ots=True, use_fontforge=True, strip_hints=False, autohint=None, verbose=False,
                 keep_long_fontnames=False):
        # autohint: None (off) or one of hinting.MODES: "missing", "bad", "all"
        self.use_ots = use_ots
        self.max_fontname = 0 if keep_long_fontnames else type1.WINDOWS_MAX_FONTNAME
        self.use_fontforge = use_fontforge and external.fontforge_available()
        self.strip_hints = strip_hints
        self.autohint = autohint
        self.verbose = verbose


# --------------------------------------------------------------------------
# sfnt (TTF / OTF / TTC)
# --------------------------------------------------------------------------
def _sfnt_glyph_count(data):
    try:
        return validate.freetype_glyph_count(data)
    except Exception:  # noqa
        return 0


def _escalate_sfnt(data, ext, res, opts, filename_hint):
    """Returns (bytes or None, log, verdict or None)."""
    log = RepairLog()
    candidates = []

    def verdict_for(out):
        return validate.validate_sfnt(out, None, use_ots=opts.use_ots, use_fontforge=opts.use_fontforge, ext=ext)

    # 1. table-level repair on the raw tables
    kind, fonts, notes = sfnt_raw.load_raw(data)
    for n in notes:
        log.add(n)
    res.method("table-repair")
    try:
        out = sfnt_tables.repair_tables(fonts[0], log, filename_hint, hint_check=validate.freetype_hinting_ok,
                                        strip_hints=opts.strip_hints)
        v = verdict_for(out)
        if v.ok:
            return out, log, v
        candidates.append((out, v))
        log.add("table-repair verification: " + v.details()[:300])
    except Exception as e:  # noqa
        log.add("table-repair raised %s: %s" % (type(e).__name__, str(e)[:120]))
        out = None

    # 2. full fontTools recompile (on repaired output if any, else original)
    res.method("fonttools-recompile")
    try:
        out2 = sfnt_tables.full_recompile(out or data, log)
        v = verdict_for(out2)
        if v.ok:
            return out2, log, v
        candidates.append((out2, v))
        log.add("recompile verification: " + v.details()[:300])
    except Exception as e:  # noqa
        log.add("recompile raised %s: %s" % (type(e).__name__, str(e)[:120]))

    # 3. OTS sanitizer output
    if opts.use_ots:
        res.method("ots-sanitize")
        for cand in [c for c, _ in candidates] + [data]:
            ok, sdata, msg = external.ots_sanitize(cand)
            if ok and sdata:
                try:
                    out3 = sfnt_tables.full_recompile(sdata, log)
                except Exception:  # noqa
                    out3 = sdata
                v = verdict_for(out3)
                if v.ok:
                    log.add("OTS-sanitised output accepted")
                    return out3, log, v
                candidates.append((out3, v))
                break

    # 4. FontForge regenerate (same format)
    if opts.use_fontforge:
        res.method("fontforge-regenerate")
        for cand in [c for c, _ in candidates] + [data]:
            src = _write_tmp(cand, ext)
            dst = src + ".out" + ext
            try:
                r = external.fontforge_regenerate(src, dst, fmt_hint=ext, keep_hints=not log.hinting_removed)
                if "error" not in r and os.path.exists(dst):
                    with open(dst, "rb") as f:
                        ffd = f.read()
                    try:
                        out4 = sfnt_tables.full_recompile(ffd, log)
                    except Exception:  # noqa
                        out4 = ffd
                    v = verdict_for(out4)
                    for w in r.get("warnings", [])[:5]:
                        log.add("FontForge: %s" % w)
                    if v.ok:
                        log.add("regenerated by FontForge (hinting instructions may have been rebuilt)")
                        return out4, log, v
                    candidates.append((out4, v))
                else:
                    log.add("FontForge regenerate: %s" % r.get("error", "no output"))
            finally:
                _unlink(src)
                _unlink(dst)
            break

    # 5. salvage: glyph-by-glyph rebuild
    res.method("salvage-rebuild")
    try:
        out5 = sfnt_tables.salvage_rebuild(data, log, filename_hint)
        v = verdict_for(out5)
        if v.ok:
            log.add("font rebuilt from salvaged glyphs (partial)")
            return out5, log, v
        candidates.append((out5, v))
    except Exception as e:  # noqa
        log.add("salvage raised %s: %s" % (type(e).__name__, str(e)[:120]))

    # nothing passed: return best scoring candidate, marked
    best = None
    for c, v in candidates:
        if best is None or v.score > best[1].score:
            best = (c, v)
    if best:
        return best[0], log, best[1]
    return None, log, None


def _repair_ttc(data, ext, res, opts, filename_hint):
    kind, fonts, notes = sfnt_raw.load_raw(data)
    log = RepairLog()
    for n in notes:
        log.add(n)
    res.method("ttc-split")
    tables_list = []
    versions = []
    sub_ok = 0
    for i, raw in enumerate(fonts):
        sub = Result(res.src)
        sub_data = sfnt_raw.build_sfnt(raw.tables, raw.sfnt_version)
        sext = ".otf" if b"CFF " in raw.tables else ".ttf"
        out, slog, v = _escalate_sfnt(sub_data, sext, sub, opts, filename_hint)
        for it in slog.items:
            log.add("subfont %d: %s" % (i, it))
        log.glyphs_total += slog.glyphs_total
        log.glyphs_lost += slog.glyphs_lost
        if out is None:
            log.add("subfont %d could not be repaired - dropped" % i)
            continue
        if v is not None and not v.ok:
            log.add("subfont %d still fails: %s" % (i, v.details()[:200]))
        else:
            sub_ok += 1
        k2, f2, _ = sfnt_raw.load_raw(out)
        tables_list.append(f2[0].tables)
        versions.append(f2[0].sfnt_version)
    if not tables_list:
        return None, log, None, len(fonts), 0
    res.method("ttc-join")
    out = sfnt_raw.build_ttc(tables_list, versions)
    v = validate.validate_sfnt(out, None, use_ots=opts.use_ots, use_fontforge=opts.use_fontforge, ext=ext)
    return out, log, v, len(fonts), sub_ok


def _maybe_autohint(out, v, ext, res, opts, log):
    """--autohint post-step: assess the (already repaired and verified) font's hinting and, if
    the chosen mode says so, replace it with ttfautohint output.  Never makes things worse: the
    hinted font must pass the same verification, otherwise the unhinted result is kept."""
    if not opts.autohint:
        return out, v
    rep = hinting.assess(out)
    res.hinting = rep.summary()
    do, why = hinting.should_autohint(rep, opts.autohint)
    if not do:
        res.hinting += " -> kept (%s)" % why
        return out, v
    if not external.find_tool("ttfautohint"):
        res.hinting += " -> NOT hinted (ttfautohint not installed)"
        log.add("--autohint: ttfautohint is not installed - font left as is")
        return out, v
    res.method("ttfautohint")
    new, msg = hinting.run_ttfautohint(out, rep)
    if new is None:
        res.hinting += " -> NOT hinted (ttfautohint failed)"
        log.add("--autohint: ttfautohint failed: %s" % (msg or "no output").strip()[:200])
        return out, v
    v2 = validate.validate_sfnt(new, None, use_ots=opts.use_ots, use_fontforge=opts.use_fontforge, ext=ext)
    if not v2.ok:
        res.hinting += " -> NOT hinted (ttfautohint output failed verification)"
        log.add("--autohint: ttfautohint output failed verification (%s) - unhinted font kept" % v2.details()[:200])
        return out, v
    rep2 = hinting.assess(new)
    if rep2.kind == "bad":
        res.hinting += " -> NOT hinted (ttfautohint output itself tested defective)"
        log.add("--autohint: ttfautohint output failed the render check (%s) - previous font kept" % rep2.reason[:200])
        return out, v
    res.hinting += " -> auto-hinted (%s)" % why
    log.add("auto-hinted with ttfautohint (%s%s)" % (why, ("; " + msg) if msg else ""))
    return new, v2


def repair_sfnt_file(data, fmt, res, opts, out_name):
    ext = "." + ("ttc" if fmt == "ttc" else fmt)
    hint = os.path.splitext(os.path.basename(res.src))[0]
    if fmt == "ttc":
        out, log, v, n_sub, n_ok = _repair_ttc(data, ext, res, opts, hint)
        if opts.autohint:
            res.hinting = "n/a (collection - ttfautohint cannot process .ttc files)"
        res.notes.extend(log.items)
        if out is None:
            res.status = STATUS_UNRECOVERABLE
            res.error = "no subfont of the collection could be recovered"
            return
        res.glyphs_total, res.glyphs_kept = log.glyphs_total, log.glyphs_total - log.glyphs_lost
        res.verification = v.summary()
        res.outputs.append((out_name, out))
        if not v.ok:
            res.status = STATUS_FAILED
            res.error = "verification still failing: " + v.details()[:500]
        elif n_ok < n_sub or log.glyphs_lost:
            res.status = STATUS_PARTIAL
        else:
            res.status = STATUS_REPAIRED if out != data else STATUS_OK
        return
    out, log, v = _escalate_sfnt(data, ext, res, opts, hint)
    if out is not None and v is not None and v.ok:
        out, v = _maybe_autohint(out, v, ext, res, opts, log)
    res.notes.extend(log.items)
    if out is None:
        res.status = STATUS_UNRECOVERABLE
        res.error = "all strategies exhausted - no usable font data"
        return
    res.glyphs_total = log.glyphs_total or _sfnt_glyph_count(out)
    res.glyphs_kept = max(0, res.glyphs_total - log.glyphs_lost)
    res.verification = v.summary() if v else ""
    res.outputs.append((out_name, out))
    if v is None or not v.ok:
        res.status = STATUS_FAILED
        res.error = "verification still failing: " + (v.details()[:500] if v else "")
        if res.glyphs_kept and res.glyphs_kept < res.glyphs_total:
            res.status = STATUS_PARTIAL
        return
    if log.glyphs_lost:
        res.status = STATUS_PARTIAL
    elif out == data:
        res.status = STATUS_OK
    else:
        # distinguish "byte-identical after normalisation" from real repairs
        real = [i for i in log.items if not i.startswith("table-repair verification")]
        res.status = STATUS_REPAIRED if real else STATUS_OK
        if res.status == STATUS_OK:
            res.notes.append("already valid - rewritten with normalised table directory/checksums")


# --------------------------------------------------------------------------
# Type 1 (+ AFM / PFM companions)
# --------------------------------------------------------------------------
def _t1_verdict(data, opts):
    checks = [validate.check_freetype(data)]
    import freetype  # noqa
    try:
        from fontTools import t1Lib
        tp = _write_tmp(data, ".pfb" if data[:1] == b"\x80" else ".pfa")
        try:
            fnt = t1Lib.T1Font(tp, encoding="latin-1")
            fnt.parse()
            n = len(fnt["CharStrings"])
        finally:
            _unlink(tp)
        checks.append(validate.Check("fontTools-t1Lib", n > 0, "%d charstrings" % n, required=False))
    except Exception as e:  # noqa
        checks.append(validate.Check("fontTools-t1Lib", False, str(e)[:160], required=False))
    if opts.use_fontforge:
        p = _write_tmp(data, ".pfb")
        try:
            checks.append(validate.check_fontforge(p))
        finally:
            _unlink(p)
    if external.find_tool("t1disasm"):
        p = _write_tmp(data, ".pfb" if data[:1] == b"\x80" else ".pfa")
        try:
            ok, msg = external.t1disasm_check(p)
            checks.append(validate.Check("t1disasm", ok, (msg or "")[:160], required=False))
        finally:
            _unlink(p)
    # NOTE: the Windows GDI check for Type 1 needs the PFM as well ("x.pfm|x.pfb");
    # it is run later in repair_type1_file() once the companion PFM exists.
    return validate.Verdict(checks)


def _t1_gdi_check(pfb_bytes, pfm_bytes):
    """Windows-only: ask GDI to load the Type 1 pair exactly as the Fonts folder / ATM would:
    AddFontResourceEx("dir\\font.pfm|dir\\font.pfb").  Returns a validate.Check."""
    if not validate.IS_WINDOWS:
        return validate.Check("WinGDI", None, "not on Windows", required=False)
    d = tempfile.mkdtemp(prefix="tfr_t1_")
    try:
        pfb = os.path.join(d, "font.pfb")
        pfm = os.path.join(d, "font.pfm")
        with open(pfb, "wb") as f:
            f.write(pfb_bytes)
        with open(pfm, "wb") as f:
            f.write(pfm_bytes)
        return validate.check_windows_gdi(pfm + "|" + pfb)
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _fontforge_t1_companions(pfb_bytes, fmt):
    """Let FontForge regenerate the font; return (pfb, pfm, afm) bytes (any may be None)."""
    src = _write_tmp(pfb_bytes, ".pfb" if fmt == "pfb" else ".pfa")
    dst = src + ".out." + fmt
    base = os.path.splitext(dst)[0]
    out = [None, None, None]
    try:
        rr = external.fontforge_regenerate(src, dst, fmt_hint=fmt)
        if "error" not in rr:
            for i, p in enumerate((dst, base + ".pfm", base + ".afm")):
                if os.path.exists(p) and os.path.getsize(p) > 0:
                    with open(p, "rb") as f:
                        out[i] = f.read()
    finally:
        for p in (src, dst, base + ".pfm", base + ".afm"):
            _unlink(p)
    return tuple(out)


def _t1_expected_glyphs(data, companions):
    """Best estimate of how many glyphs the original Type 1 font contained, from evidence that
    does not depend on the (possibly unreadable) charstrings: the /CharStrings N count or
    /Encoding entries in whatever can be read, and the companion AFM/PFM character counts."""
    cands = [0]
    try:
        parts = type1.split_type1(data)
        clear = parts.clear
        cands.append(len(set(re.findall(rb"dup\s+(\d+)\s*/[^\s/]+\s+put", clear))))
        m = re.search(rb"/CharStrings\s+(\d+)\s+dict", parts.plain or b"")
        if m:
            cands.append(int(m.group(1)))
    except Exception:  # noqa
        pass
    comp = companions or {}
    try:
        if comp.get("afm"):
            a = pfm_afm.parse_afm(comp["afm"][1])
            cands.append(len(a.chars))
    except Exception:  # noqa
        pass
    try:
        if comp.get("pfm"):
            p = pfm_afm.parse_pfm(comp["pfm"][1])
            if p.last_char > p.first_char:
                cands.append(sum(1 for w in p.extents if w) or (p.last_char - p.first_char + 1))
    except Exception:  # noqa
        pass
    return max(cands)


def repair_type1_file(data, fmt, res, opts, out_name, companions=None):
    """companions: dict with optional 'afm', 'pfm' -> (name, bytes); also names for generation
    via 'afm_name'/'pfm_name'."""
    companions = companions or {}
    log = RepairLog()
    hint = os.path.splitext(os.path.basename(res.src))[0]
    res.method("type1-repair")
    r = None
    try:
        r = type1.repair_type1(data, log, hint, out_kind=fmt, glyph_check_factory=_ft_glyph_checker_factory, max_fontname=opts.max_fontname)
    except type1.T1Error as e:
        log.add("Type 1 parse: %s" % e)
    out = r.data if r else None
    v = _t1_verdict(out, opts) if out else None
    if (v is None or not v.ok) and external.find_tool("t1asm"):
        # escalate: independent re-serialisation through t1utils (t1disasm | t1asm)
        res.method("t1utils-roundtrip")
        t1d, msg = external.t1utils_roundtrip(out or data, out_kind=fmt)
        if t1d:
            try:
                log2 = RepairLog()
                r2 = type1.repair_type1(t1d, log2, hint, out_kind=fmt, glyph_check_factory=_ft_glyph_checker_factory, max_fontname=opts.max_fontname)
                v2 = _t1_verdict(r2.data, opts)
                if v2.ok and (v is None or v2.score >= v.score) and r2.total > 0:
                    log.add("re-serialised by t1utils (t1disasm | t1asm)")
                    r, out, v = r2, r2.data, v2
            except type1.T1Error as e:
                log.add("t1utils output unusable: %s" % e)
        else:
            log.add("t1utils round-trip: %s" % (msg or "no output")[:160])
    if (v is None or not v.ok) and opts.use_fontforge:
        # escalate: FontForge regenerate (same format), also handles MM fonts
        res.method("fontforge-regenerate")
        src = _write_tmp(out or data, ".pfb" if fmt == "pfb" else ".pfa")
        dst = src + ".out." + fmt
        try:
            if r is not None and r.mm:
                rr = external.fontforge_mm_instance(src, dst)
            else:
                rr = external.fontforge_regenerate(src, dst, fmt_hint=fmt)
            if "error" not in rr and os.path.exists(dst):
                with open(dst, "rb") as f:
                    ffd = f.read()
                log2 = RepairLog()
                try:
                    r2 = type1.repair_type1(ffd, log2, hint, out_kind=fmt, glyph_check_factory=_ft_glyph_checker_factory, max_fontname=opts.max_fontname)
                    v2 = _t1_verdict(r2.data, opts)
                    if v2.ok and (v is None or v2.score >= v.score) and r2.total > 0:
                        log.add("regenerated by FontForge")
                        r, out, v = r2, r2.data, v2
                except type1.T1Error as e:
                    log.add("FontForge output unusable: %s" % e)
            else:
                log.add("FontForge regenerate: %s" % rr.get("error", "no output"))
        finally:
            _unlink(src)
            _unlink(dst)
    res.notes.extend(log.items)
    if out is None or r is None or r.total == 0:
        res.status = STATUS_UNRECOVERABLE
        res.error = "no charstrings could be recovered"
        return
    res.glyphs_total = r.total
    res.glyphs_kept = r.total - r.bad
    # A FontForge/t1utils regenerate of a font whose eexec section had lost sync may come back
    # with only a handful of glyphs.  Compare against what the original font / its metrics files
    # say the glyph count should be, so a 1-glyph "success" is reported as partial, not repaired.
    expected = _t1_expected_glyphs(data, companions)
    if "fontforge-regenerate" in res.methods and expected and r.total < expected * 0.9:
        res.glyphs_total = expected
        res.glyphs_kept = min(res.glyphs_kept, r.total)
        log.add("only %d of ~%d glyphs survived the regenerate (expected count taken from the original "
                "font's encoding / metrics files) - the remaining glyphs were lost inside the unreadable eexec "
                "section" % (r.total, expected))
        res.notes.append(log.items[-1])
        r.partial = True
    res.verification = v.summary()
    res.outputs.append((out_name, out))
    if r.mm:
        res.notes.append("Multiple Master font: kept as MM (Windows GDI does not support MM Type 1; FontForge can create an instance)")
    if not v.ok:
        res.status = STATUS_FAILED
        res.error = "verification still failing: " + v.details()[:500]
    elif r.bad or r.partial:
        res.status = STATUS_PARTIAL
    elif r.changed:
        res.status = STATUS_REPAIRED
    else:
        res.status = STATUS_OK

    # companions
    try:
        inf = pfm_afm.t1_info(r.clear, r.plain, out)
    except Exception as e:  # noqa
        res.notes.append("metrics extraction failed - companions not written: %s" % str(e)[:100])
        return
    clog = RepairLog()
    kern_names = []
    afm_src = companions.get("afm")
    pfm_src = companions.get("pfm")
    if afm_src:
        try:
            kern_names = pfm_afm.parse_afm(afm_src[1]).kern
        except Exception:  # noqa
            pass
    pfm_bytes = None
    if pfm_src:
        try:
            pfm_bytes, kn = pfm_afm.repair_pfm(pfm_src[1], inf, clog, kern_names)
            if not kern_names:
                kern_names = kn
            res.method("pfm-repair")
        except Exception as e:  # noqa
            clog.add("PFM unreadable (%s) - regenerated from the font" % str(e)[:80])
    if pfm_bytes is None:
        pfm_bytes = pfm_afm.build_pfm(pfm_afm.generate_pfm(inf, kern_names))
        res.method("pfm-generate")
    afm_bytes = None
    if afm_src:
        try:
            afm_bytes = pfm_afm.repair_afm(afm_src[1], inf, clog, kern_names)
            res.method("afm-repair")
        except Exception as e:  # noqa
            clog.add("AFM unreadable (%s) - regenerated from the font" % str(e)[:80])
    if afm_bytes is None:
        a = pfm_afm.generate_afm(inf)
        if kern_names:
            a.kern = kern_names
        afm_bytes = pfm_afm.write_afm(a)
        res.method("afm-generate")
    vp = pfm_afm.validate_pfm(pfm_bytes)
    va = pfm_afm.validate_afm(afm_bytes)
    if vp:
        clog.add("PFM still reports: %s" % "; ".join(vp)[:200])
    if va:
        clog.add("AFM still reports: %s" % "; ".join(va)[:200])
    res.notes.extend(clog.items)

    # ---- Windows only: real GDI install test of the PFM|PFB pair, with escalation ----
    if validate.IS_WINDOWS and res.status != STATUS_FAILED:
        gdi = _t1_gdi_check(out, pfm_bytes)
        if gdi.ok is False:
            res.notes.append("GDI rejected the PFM|PFB pair (%s) - trying alternatives" % gdi.detail)
            tried = []
            # (1) a PFM generated from the repaired font instead of the repaired original PFM
            if pfm_src:
                cand = pfm_afm.build_pfm(pfm_afm.generate_pfm(inf, kern_names))
                g2 = _t1_gdi_check(out, cand)
                tried.append("generated-pfm")
                if g2.ok:
                    pfm_bytes, gdi = cand, g2
                    res.method("pfm-generate")
                    res.notes.append("PFM regenerated from the font - GDI accepted it")
            # (2) FontForge-generated PFM for the current PFB, then (3) FontForge-regenerated PFB + PFM
            if gdi.ok is False and opts.use_fontforge:
                ff_pfb, ff_pfm, ff_afm = _fontforge_t1_companions(out, fmt)
                if ff_pfm:
                    g2 = _t1_gdi_check(out, ff_pfm)
                    tried.append("fontforge-pfm")
                    if g2.ok:
                        pfm_bytes, gdi = ff_pfm, g2
                        res.method("fontforge-pfm")
                        res.notes.append("PFM written by FontForge - GDI accepted it")
                if gdi.ok is False and ff_pfb and ff_pfm:
                    tried.append("fontforge-pfb+pfm")
                    try:
                        log3 = RepairLog()
                        r3 = type1.repair_type1(ff_pfb, log3, hint, out_kind=fmt, glyph_check_factory=_ft_glyph_checker_factory, max_fontname=opts.max_fontname)
                        v3 = _t1_verdict(r3.data, opts)
                        if v3.ok and r3.total > 0:
                            inf3 = pfm_afm.t1_info(r3.clear, r3.plain, r3.data)
                            cands = [("fontforge-pfm", ff_pfm), ("generated-pfm", pfm_afm.build_pfm(pfm_afm.generate_pfm(inf3, kern_names)))]
                            for nm, cand in cands:
                                g3 = _t1_gdi_check(r3.data, cand)
                                if g3.ok:
                                    out, r, v, inf, pfm_bytes, gdi = r3.data, r3, v3, inf3, cand, g3
                                    res.outputs[-1] = (out_name, out)
                                    res.glyphs_total = r.total
                                    res.glyphs_kept = r.total - r.bad
                                    res.method("fontforge-regenerate")
                                    res.notes.append("PFB regenerated by FontForge (%s) - GDI accepted it" % nm)
                                    if not afm_src:
                                        a = pfm_afm.generate_afm(inf)
                                        if kern_names:
                                            a.kern = kern_names
                                        afm_bytes = pfm_afm.write_afm(a)
                                    break
                    except Exception as e:  # noqa
                        res.notes.append("FontForge PFB alternative unusable: %s" % str(e)[:100])
            if gdi.ok is False:
                res.notes.append("all alternatives rejected by GDI: " + ", ".join(tried))
        checks = list(v.checks) + [gdi]
        v = validate.Verdict(checks)
        res.verification = v.summary()
        if gdi.ok is False:
            res.status = STATUS_FAILED
            res.error = "verification still failing: " + v.details()[:500]
        elif res.status == STATUS_OK and r.changed:
            res.status = STATUS_REPAIRED

    stem = os.path.splitext(out_name)[0]
    res.companions.append((companions.get("pfm_name") or stem + ".pfm", pfm_bytes))
    res.companions.append((companions.get("afm_name") or stem + ".afm", afm_bytes))
    if res.status == STATUS_OK and (clog.items or not pfm_src or not afm_src):
        res.status = STATUS_REPAIRED


# --------------------------------------------------------------------------
# .fon / .fnt
# --------------------------------------------------------------------------
def repair_fon_file(data, fmt, res, opts, out_name):
    log = RepairLog()
    res.method("ne-rebuild")
    try:
        out, total, kept, changed = fon.repair_fon(data, log, os.path.basename(res.src))
    except fon.FonError as e:
        res.notes.extend(log.items)
        res.status = STATUS_UNRECOVERABLE
        res.error = str(e)
        return
    res.notes.extend(log.items)
    res.glyphs_total, res.glyphs_kept = total, kept
    if log.glyphs_total:
        res.glyphs_total, res.glyphs_kept = log.glyphs_total, log.glyphs_total - log.glyphs_lost
        res.notes.append("%d of %d FONT resources listed in the NE table were present" % (kept, total))
    checks = [validate.Check("NE/FNT-structure", not fon.validate_fon(out), "; ".join(fon.validate_fon(out))[:200]),
              validate.check_freetype(out, hinted_sample=0)]
    # FreeType's winfnt driver rejects zero-width glyph cells that Windows accepts -> advisory only
    checks[1].required = False
    if opts.use_fontforge and fmt == "fon":
        p = _write_tmp(out, ".fon")
        try:
            checks.append(validate.check_fontforge(p))
        finally:
            _unlink(p)
    if validate.IS_WINDOWS:
        p = _write_tmp(out, "." + fmt)
        try:
            checks.append(validate.check_windows_gdi(p))
        finally:
            _unlink(p)
    v = validate.Verdict(checks)
    res.verification = v.summary()
    res.outputs.append((out_name, out))
    if not v.ok:
        res.status = STATUS_FAILED
        res.error = "verification still failing: " + v.details()[:400]
    elif kept < total or log.glyphs_lost:
        res.status = STATUS_PARTIAL
    elif changed:
        res.status = STATUS_REPAIRED
    else:
        res.status = STATUS_OK


# --------------------------------------------------------------------------
# entry
# --------------------------------------------------------------------------
def repair_file(src_path, out_name, opts, companions=None):
    """Repair one font file.  Returns Result.  out_name is the bare output file
    name (the caller decides the directory)."""
    res = Result(src_path)
    try:
        with open(src_path, "rb") as f:
            data = f.read()
    except Exception as e:  # noqa
        res.error = "cannot read: %s" % e
        return res
    try:
        reason = sanity_precheck(data, src_path)
        res.format = detect_format(data, src_path)
        if reason:
            res.status = STATUS_UNRECOVERABLE
            res.error = reason
            res.notes.append("sanity pre-check: " + reason)
            return res
        fmt = res.format
        if fmt in NOT_INSTALLABLE:
            res.status = STATUS_SKIPPED
            res.error = "%s - not installable on Windows; not repaired" % NOT_INSTALLABLE[fmt]
            return res
        if fmt in ("afm", "pfm"):
            res.status = STATUS_SKIPPED
            res.error = ("standalone metrics file - no .pfb/.pfa with the same name was found next to it, so there is no font to "
                         "repair it against (an .afm/.pfm cannot be installed on its own); copied unchanged to Skipped\\")
            return res
        if fmt == "unknown":
            res.status = STATUS_UNRECOVERABLE
            res.error = "format not recognised by content"
            return res
        if fmt in SFNT_EXTS:
            repair_sfnt_file(data, fmt, res, opts, out_name)
        elif fmt in ("pfb", "pfa"):
            repair_type1_file(data, fmt, res, opts, out_name, companions)
        elif fmt in ("fon", "fnt"):
            repair_fon_file(data, fmt, res, opts, out_name)
        else:
            res.status = STATUS_SKIPPED
            res.error = "unsupported format %s" % fmt
    except Exception as e:  # noqa
        res.status = STATUS_FAILED
        res.error = "internal error %s: %s" % (type(e).__name__, str(e)[:200])
        res.notes.append(traceback.format_exc(limit=3)[-600:])
    return res
