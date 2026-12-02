"""
TrueType hinting assessment + ttfautohint driver (the --autohint option).

What we can and cannot tell about hinting
-----------------------------------------
Whether a font has hinting, whether it was produced by ttfautohint, and whether the hinting
*breaks* glyphs can all be measured.  Whether hand-made hinting is *beautiful* cannot: that is a
designer's judgement.  So the classes below are deliberately conservative:

  none        no glyph has instructions (an fpgm/prep/cvt alone does nothing visible)
  ttfautohint the font already carries ttfautohint output (TTFA table or version string)
  bad         hinting exists but is demonstrably defective: FreeType cannot execute it, it covers
              only a small fraction of the glyphs, or rendering hinted vs. unhinted at 9-20 ppem
              makes glyphs vanish, explode, collapse or drift by several pixels
  good        hinting exists, covers the font, and no defect was found - "good" means
              "no defect detected", not "expertly hinted"
  n/a         ttfautohint cannot process this font: CFF/PostScript outlines (.otf), variable
              fonts, or collections (.ttc)

Modes for --autohint:
  missing   hint only fonts classed 'none'
  bad       (default) hint fonts classed 'none' or 'bad'
  all       strip whatever hinting is there and re-hint every TrueType font
"""
import io
import math
import re

from . import external

MODES = ("missing", "bad", "all")

# thresholds for the render comparison
_SAMPLE_PPEM = (9, 11, 13, 16, 20)
_MAX_SAMPLE_GLYPHS = 96
_COVERAGE_MIN = 0.25        # fraction of contour glyphs that must carry instructions
_DAMAGE_MAX = 0.05          # fraction of (glyph, ppem) renders allowed to be defective
_VANISH_MAX = 0.02          # fraction of renders where a visible glyph disappears


class HintReport(object):
    def __init__(self):
        self.kind = "unknown"
        self.reason = ""
        self.instructed = 0        # glyphs with a non-empty program
        self.contour_glyphs = 0    # glyphs with outlines (composites count)
        self.fpgm = self.prep = self.cvt = 0
        self.damaged = 0
        self.vanished = 0
        self.renders = 0
        self.worst = ""

    def summary(self):
        s = self.kind
        if self.reason:
            s += " (" + self.reason + ")"
        return s


def _tt(data):
    from fontTools.ttLib import TTFont
    return TTFont(io.BytesIO(data), lazy=False, recalcBBoxes=False, recalcTimestamp=False)


def _count_instructions(tt, rep):
    glyf = tt["glyf"]
    for gname in tt.getGlyphOrder():
        try:
            g = glyf.glyphs[gname]
            g.expand(glyf)
        except Exception:  # noqa
            continue
        if getattr(g, "numberOfContours", 0) == 0:
            continue
        rep.contour_glyphs += 1
        prog = getattr(g, "program", None)
        if prog is None:
            continue
        try:
            if len(prog.getBytecode()) >= 2:
                rep.instructed += 1
        except Exception:  # noqa
            pass
    for tag, attr in (("fpgm", "fpgm"), ("prep", "prep")):
        if tag in tt:
            try:
                setattr(rep, attr, len(tt[tag].program.getBytecode()))
            except Exception:  # noqa
                pass
    if "cvt " in tt:
        try:
            rep.cvt = len(tt["cvt "].values)
        except Exception:  # noqa
            pass


def _is_ttfautohint(tt):
    if "TTFA" in tt:
        return True
    try:
        for rec in tt["name"].names:
            if rec.nameID == 5 and "ttfautohint" in rec.toUnicode().lower():
                return True
    except Exception:  # noqa
        pass
    return False


def _sample_glyph_ids(tt):
    """Prefer encoded Latin letters/digits (the glyphs hinting matters most for); fall back to
    any glyphs with contours."""
    ids = []
    try:
        cmap = tt.getBestCmap() or {}
        order = tt.getGlyphOrder()
        idx = {n: i for i, n in enumerate(order)}
        for cp in list(range(0x30, 0x3A)) + list(range(0x41, 0x5B)) + list(range(0x61, 0x7B)):
            n = cmap.get(cp)
            if n in idx:
                ids.append(idx[n])
    except Exception:  # noqa
        pass
    if len(ids) < 20:
        try:
            glyf = tt["glyf"]
            for i, n in enumerate(tt.getGlyphOrder()):
                g = glyf.glyphs.get(n)
                if g is not None and getattr(g, "numberOfContours", 0) != 0:
                    ids.append(i)
                if len(ids) >= _MAX_SAMPLE_GLYPHS:
                    break
        except Exception:  # noqa
            pass
    seen, out = set(), []
    for i in ids:
        if i not in seen:
            seen.add(i)
            out.append(i)
    return out[:_MAX_SAMPLE_GLYPHS]


def _bbox_px(face):
    o = face.glyph.outline
    pts = o.points
    if not pts:
        return None, []
    xs = [p[0] / 64.0 for p in pts]
    ys = [p[1] / 64.0 for p in pts]
    return (min(xs), min(ys), max(xs), max(ys)), list(zip(xs, ys))


def _render_compare(data, ids, rep):
    """Load each sample glyph unhinted and hinted (native TrueType interpreter) at several
    sizes and count renders where the hinted result is clearly broken."""
    try:
        import freetype as ft
    except Exception:  # noqa
        return None
    try:
        face = ft.Face(io.BytesIO(data))
    except Exception:  # noqa
        return None
    hinted_flags = ft.FT_LOAD_DEFAULT | ft.FT_LOAD_NO_AUTOHINT | ft.FT_LOAD_TARGET_NORMAL | ft.FT_LOAD_NO_BITMAP
    unhinted_flags = ft.FT_LOAD_NO_HINTING | ft.FT_LOAD_NO_BITMAP
    worst = (0.0, "")
    for ppem in _SAMPLE_PPEM:
        try:
            face.set_pixel_sizes(0, ppem)
        except Exception:  # noqa
            continue
        tol = max(3.0, 0.2 * ppem)   # pixels a point may legitimately move
        for gid in ids:
            try:
                face.load_glyph(gid, unhinted_flags)
                ubox, upts = _bbox_px(face)
                uadv = face.glyph.advance.x / 64.0
            except Exception:  # noqa
                continue
            rep.renders += 1
            try:
                face.load_glyph(gid, hinted_flags)
                hbox, hpts = _bbox_px(face)
                hadv = face.glyph.advance.x / 64.0
            except Exception as e:  # noqa
                rep.damaged += 1
                rep.worst = rep.worst or ("glyph %d @%dppem: hinted load failed (%s)" % (gid, ppem, str(e)[:60]))
                continue
            if ubox is None:
                continue
            uw, uh = ubox[2] - ubox[0], ubox[3] - ubox[1]
            if hbox is None or (hbox[2] - hbox[0]) < 0.01 and (hbox[3] - hbox[1]) < 0.01:
                if uw > 0.6 and uh > 0.6:
                    rep.damaged += 1
                    rep.vanished += 1
                    rep.worst = rep.worst or ("glyph %d @%dppem: visible glyph vanishes when hinted" % (gid, ppem))
                continue
            hw, hh = hbox[2] - hbox[0], hbox[3] - hbox[1]
            bad = ""
            # exploded: bbox grows by more than the tolerance and by more than 50%
            if (hw - uw > tol and hw > 1.5 * uw) or (hh - uh > tol and hh > 1.5 * uh):
                bad = "outline explodes from %.1fx%.1f to %.1fx%.1f px" % (uw, uh, hw, hh)
            # collapsed: a glyph of reasonable size shrinks to under 40% of its height
            elif uh >= 4 and hh < 0.4 * uh:
                bad = "outline collapses from %.1f to %.1f px tall" % (uh, hh)
            # advance width thrown far off (hinting rounds to whole pixels; +-1.5 px is normal)
            elif abs(hadv - uadv) > max(1.5, 0.15 * ppem):
                bad = "advance width %.1f px becomes %.1f px" % (uadv, hadv)
            # individual points flung away
            elif len(hpts) == len(upts) and upts:
                d = max(math.hypot(a[0] - b[0], a[1] - b[1]) for a, b in zip(hpts, upts))
                if d > tol:
                    bad = "a point moves %.1f px" % d
                if d > worst[0]:
                    worst = (d, "glyph %d @%dppem" % (gid, ppem))
            if bad:
                rep.damaged += 1
                rep.worst = rep.worst or ("glyph %d @%dppem: %s" % (gid, ppem, bad))
    return True


def assess(data):
    """Classify the hinting of a TrueType font.  Returns HintReport (never raises)."""
    rep = HintReport()
    try:
        tt = _tt(data)
    except Exception as e:  # noqa
        rep.kind = "unknown"
        rep.reason = "fontTools cannot open the font: %s" % str(e)[:80]
        return rep
    try:
        if "glyf" not in tt:
            rep.kind = "n/a"
            rep.reason = "PostScript/CFF outlines - ttfautohint only hints TrueType outlines; CFF stem hints are left as they are"
            return rep
        if "fvar" in tt or "gvar" in tt:
            rep.kind = "n/a"
            rep.reason = "variable font - ttfautohint cannot hint variable fonts"
            return rep
        _count_instructions(tt, rep)
        if rep.contour_glyphs == 0:
            rep.kind = "n/a"
            rep.reason = "no outlines"
            return rep
        if rep.instructed == 0:
            rep.kind = "none"
            rep.reason = "no glyph carries instructions" + (" (fpgm/prep present but unused)" if rep.fpgm or rep.prep else "")
            return rep
        if _is_ttfautohint(tt):
            rep.kind = "ttfautohint"
            rep.reason = "already hinted by ttfautohint (%d of %d glyphs instructed)" % (rep.instructed, rep.contour_glyphs)
            return rep
        coverage = rep.instructed / float(rep.contour_glyphs)
        if coverage < _COVERAGE_MIN:
            rep.kind = "bad"
            rep.reason = "only %d of %d outline glyphs are hinted (%.0f%%)" % (rep.instructed, rep.contour_glyphs, coverage * 100)
            return rep
        ids = _sample_glyph_ids(tt)
        ok = _render_compare(data, ids, rep)
        if ok is None:
            rep.kind = "good"
            rep.reason = "%d of %d glyphs hinted; render check skipped (freetype-py unavailable)" % (rep.instructed, rep.contour_glyphs)
            return rep
        if rep.renders == 0:
            rep.kind = "good"
            rep.reason = "%d of %d glyphs hinted; nothing renderable to test" % (rep.instructed, rep.contour_glyphs)
            return rep
        dr = rep.damaged / float(rep.renders)
        vr = rep.vanished / float(rep.renders)
        if dr > _DAMAGE_MAX or vr > _VANISH_MAX:
            rep.kind = "bad"
            rep.reason = "%d of %d test renders defective (%.0f%%) - e.g. %s" % (rep.damaged, rep.renders, dr * 100, rep.worst)
            return rep
        rep.kind = "good"
        rep.reason = "%d of %d glyphs hinted, %d test renders at 9-20 ppem, %d defective" % (
            rep.instructed, rep.contour_glyphs, rep.renders, rep.damaged)
        return rep
    except Exception as e:  # noqa
        rep.kind = "unknown"
        rep.reason = "assessment failed: %s" % str(e)[:80]
        return rep
    finally:
        try:
            tt.close()
        except Exception:  # noqa
            pass


def should_autohint(rep, mode):
    """(bool, reason)"""
    if rep.kind == "n/a":
        return False, rep.reason
    if mode == "all":
        return rep.kind != "n/a", "mode=all"
    if rep.kind == "none":
        return True, "no hinting"
    if rep.kind == "bad" and mode == "bad":
        return True, "defective hinting"
    if rep.kind == "ttfautohint":
        return False, "already ttfautohint output"
    if rep.kind == "unknown":
        return False, "hinting could not be assessed"
    return False, "existing hinting kept"


def _strip_for_rehint(data):
    """Remove old hints and the TTFA table so ttfautohint accepts the font again."""
    try:
        from fontTools.ttLib import TTFont
        from fontTools.ttLib.tables.ttProgram import Program
        tt = TTFont(io.BytesIO(data), recalcBBoxes=False, recalcTimestamp=False)
        for t in ("fpgm", "prep", "cvt ", "hdmx", "LTSH", "VDMX", "TTFA"):
            if t in tt:
                del tt[t]
        if "glyf" in tt:
            glyf = tt["glyf"]
            for n in tt.getGlyphOrder():
                g = glyf.glyphs.get(n)
                if g is None:
                    continue
                g.expand(glyf)
                if hasattr(g, "program"):
                    g.program = Program()
        out = io.BytesIO()
        tt.save(out)
        return out.getvalue()
    except Exception:  # noqa
        return data


def _restore_name_records(orig_data, new_data):
    """ttfautohint rewrites the name table and drops records it considers duplicates - in
    particular the (3,0) Windows-Symbol records of a symbol font, keeping only (3,1).  Windows
    GDI insists that a (3,0)-cmap font also has (3,0) name records and refuses the font
    otherwise.  Put back every (platform, encoding, language, nameID) record that existed before
    and is gone afterwards; records ttfautohint changed (the version string) are kept as is.
    Returns (bytes, number of records restored)."""
    try:
        old = _tt(orig_data)
        new = _tt(new_data)
        if "name" not in old or "name" not in new:
            return new_data, 0
        have = set((r.platformID, r.platEncID, r.langID, r.nameID) for r in new["name"].names)
        added = 0
        for r in old["name"].names:
            key = (r.platformID, r.platEncID, r.langID, r.nameID)
            if key in have:
                continue
            # prefer ttfautohint's text when it rewrote the same nameID for another encoding
            # of the same platform (e.g. the version string), so all encodings agree
            twin = [n for n in new["name"].names
                    if n.platformID == r.platformID and n.langID == r.langID and n.nameID == r.nameID]
            string = twin[0].string if twin else r.string
            new["name"].names.append(_make_name_record(r, string))
            have.add(key)
            added += 1
        if not added:
            return new_data, 0
        out = io.BytesIO()
        new.save(out)
        return out.getvalue(), added
    except Exception:  # noqa
        return new_data, 0


def _make_name_record(template, string):
    from fontTools.ttLib.tables._n_a_m_e import NameRecord
    rec = NameRecord()
    rec.platformID = template.platformID
    rec.platEncID = template.platEncID
    rec.langID = template.langID
    rec.nameID = template.nameID
    rec.string = string
    return rec


def run_ttfautohint(data, rep):
    """Run ttfautohint on a TrueType font.  Returns (bytes or None, message).

    Retries with --symbol when the font has no Latin/Cyrillic/Greek letters (or no Unicode
    cmap at all - symbol fonts with only a (3,0) subtable), and with --ignore-restrictions when
    the OS/2 fsType "restricted license embedding" bit is set: ttfautohint refuses such fonts as
    a courtesy, but the repair has already rewritten the font's tables, so refusing only the
    hinting step would be pointless.  Both retries are reported in the returned message.
    """
    if rep.kind in ("ttfautohint", "good", "bad"):
        data = _strip_for_rehint(data)
    symbol = False
    ignore = False
    notes = []
    for _ in range(3):
        out, msg = external.ttfautohint(data, symbol=symbol, ignore_restrictions=ignore)
        if out is not None:
            out, restored = _restore_name_records(data, out)
            if restored:
                notes.append("%d name record(s) ttfautohint had dropped were put back (Windows needs e.g. "
                             "(3,0) name records for a (3,0) symbol cmap)" % restored)
            return out, "; ".join(notes)
        if not msg:
            break
        if not symbol and re.search(r"no blue zone|symbol|standard character|Unicode character map", msg, re.I):
            symbol = True
            notes.append("hinted as a symbol font (no Latin/Cyrillic/Greek letters or no Unicode cmap to derive blue zones from)")
            continue
        if not ignore and re.search(r"fsType", msg):
            ignore = True
            notes.append("OS/2 fsType 'restricted license embedding' bit is set - ttfautohint run with --ignore-restrictions (the font is being repaired anyway; the bit itself is left unchanged)")
            continue
        break
    return None, msg
