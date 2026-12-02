"""
Worker script executed *inside* FontForge's Python (fontforge -lang=py -script,
ffpython.exe, or a system python that has the fontforge module).

Usage:
    ff_worker.py validate   <font>
    ff_worker.py regen      <src> <dst> <fmt_hint> <keep_hints 0|1>
    ff_worker.py mminstance <src.pfb> <dst.pfb>

Prints one line "@@TFR@@{json}" with the result.
"""
import json
import os
import sys

try:
    import fontforge  # noqa
except ImportError:
    print("@@TFR@@" + json.dumps({"error": "fontforge module not importable in %s" % sys.executable}))
    sys.exit(2)


def emit(d):
    sys.stdout.write("@@TFR@@" + json.dumps(d) + "\n")
    sys.stdout.flush()


def _open(path):
    # fontforge prints warnings to stderr; errors raise
    return fontforge.open(path, ("fstypepermitted", "hidewindow", "alltables"))


def cmd_validate(path):
    res = {"ok": False}
    try:
        f = _open(path)
    except Exception as e:  # noqa
        res["error"] = "open failed: %s" % e
        emit(res)
        return
    try:
        n = 0
        bad = 0
        for g in f.glyphs():
            n += 1
            try:
                v = g.validate(True)
                # bit 0x1 open contour, 0x2 intersect, 0x4 wrong dir, 0x8 flipped refs, 0x10 missing extrema,
                # 0x20 missing glyph name, 0x40 too many points, 0x80 too many hints, 0x100 bad glyph name,
                # 0x200 toomany contours, 0x400 toodeeprefs, 0x800 ptmatchrefsoutofdate, 0x1000 refsbadtransform,
                # 0x2000 mixedcontours, 0x4000 glyphnamemissing, 0x8000 nonintegral, 0x10000 missing anchor,
                # 0x20000 duplicate glyph, 0x40000 duplicate unicode, 0x80000 overlapped hints,
                # 0x100000 bad TrueType instructions? (fontforge: 0x100000 = invalid instruction?)
                # Only "fatal" classes are counted here.
                if v & (0x8 | 0x400 | 0x1000):
                    bad += 1
            except Exception:  # noqa
                bad += 1
        res.update({"ok": True, "glyphs": n, "bad_glyphs": bad, "fontname": f.fontname,
                    "familyname": f.familyname, "fullname": f.fullname, "is_mm": bool(getattr(f, "is_cid", False)) and False})
        try:
            res["is_mm"] = f.is_mm() if callable(getattr(f, "is_mm", None)) else False
        except Exception:  # noqa
            res["is_mm"] = False
    except Exception as e:  # noqa
        res["error"] = "glyph iteration failed: %s" % e
    finally:
        try:
            f.close()
        except Exception:  # noqa
            pass
    emit(res)


def cmd_regen(src, dst, fmt_hint, keep_hints):
    res = {"ok": False}
    try:
        f = _open(src)
    except Exception as e:  # noqa
        res["error"] = "open failed: %s" % e
        emit(res)
        return
    try:
        ext = os.path.splitext(dst)[1].lower()
        flags = ["opentype", "old-kern", "dummy-dsig"]
        if ext in (".ttf", ".ttc"):
            flags = ["opentype", "old-kern"]
        if ext in (".pfb", ".pfa"):
            flags = ["afm", "pfm", "tfm"] if False else ["afm", "pfm"]
        if keep_hints:
            # FontForge keeps TrueType instructions for untouched glyphs by default.
            pass
        else:
            flags.append("omit-instructions")
        # keep names/encoding; make sure the font has a usable name
        if not f.fontname:
            f.fontname = "Font"
        if not f.familyname:
            f.familyname = f.fontname
        if not f.fullname:
            f.fullname = f.familyname
        if ext in (".pfb", ".pfa"):
            # Type 1 cannot hold more than 256 encoded glyphs; keep existing encoding
            pass
        f.generate(dst, flags=tuple(flags))
        res.update({"ok": os.path.exists(dst) and os.path.getsize(dst) > 0, "glyphs": sum(1 for _ in f.glyphs())})
    except Exception as e:  # noqa
        res["error"] = "generate failed: %s" % e
    finally:
        try:
            f.close()
        except Exception:  # noqa
            pass
    emit(res)


def cmd_mminstance(src, dst):
    """Export the default instance of a Multiple Master Type 1 font as a plain Type 1 font."""
    res = {"ok": False}
    try:
        f = _open(src)
    except Exception as e:  # noqa
        res["error"] = "open failed: %s" % e
        emit(res)
        return
    try:
        inst = None
        if hasattr(f, "is_mm") and f.is_mm():
            try:
                f.mm_normalize if False else None
                inst = f.mm_blend if False else None
            except Exception:  # noqa
                inst = None
            # In FontForge python the open MM font acts as its default instance when generating
        f.generate(dst, flags=("afm", "pfm"))
        res.update({"ok": os.path.exists(dst) and os.path.getsize(dst) > 0, "glyphs": sum(1 for _ in f.glyphs())})
    except Exception as e:  # noqa
        res["error"] = "generate failed: %s" % e
    finally:
        try:
            f.close()
        except Exception:  # noqa
            pass
    emit(res)


def main(argv):
    if len(argv) < 2:
        emit({"error": "no command"})
        return 1
    cmd = argv[1]
    if cmd == "validate":
        cmd_validate(argv[2])
    elif cmd == "regen":
        cmd_regen(argv[2], argv[3], argv[4] if len(argv) > 4 else "", (argv[5] if len(argv) > 5 else "1") == "1")
    elif cmd == "mminstance":
        cmd_mminstance(argv[2], argv[3])
    else:
        emit({"error": "unknown command %s" % cmd})
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
