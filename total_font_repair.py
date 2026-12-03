#!/usr/bin/env python3
"""
total_font_repair.py - exhaustive font repair for Windows-installable fonts.

Usage:
  python total_font_repair.py <source folder>
  python total_font_repair.py <source folder> <destination folder>
  python total_font_repair.py <font file>
  python total_font_repair.py <font file> <destination font file>

Formats: TrueType (.ttf), OpenType (.otf), collections (.ttc/.otc),
Type 1 (.pfb/.pfa with .afm/.pfm companions), Windows bitmap/vector .fon/.fnt.
Python 3.9+.
"""
import argparse
import csv
import importlib
import multiprocessing
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

PIP_PACKAGES = [
    # (import name, pip name, required)
    ("fontTools", "fonttools>=4.38", True),
    ("freetype", "freetype-py", True),
    ("brotli", "brotli", False),
    ("ots", "opentype-sanitizer", True),
]

FONT_EXTS = {".ttf", ".otf", ".ttc", ".otc", ".pfb", ".pfa", ".fon", ".fnt", ".afm", ".pfm",
             ".woff", ".woff2", ".eot", ".dfont"}


# --------------------------------------------------------------------------
# dependency check
# --------------------------------------------------------------------------
def check_python_deps(auto_install=True):
    missing = []
    for mod, pipname, required in PIP_PACKAGES:
        try:
            importlib.import_module(mod)
        except ImportError:
            missing.append((mod, pipname, required))
    if not missing:
        return True
    print("Missing Python packages: " + ", ".join(p for _, p, _ in missing))
    if auto_install:
        cmd = [sys.executable, "-m", "pip", "install", "--user"] + [p for _, p, _ in missing]
        print("Installing: " + " ".join(cmd))
        try:
            subprocess.check_call(cmd)
        except Exception as e:  # noqa
            print("Automatic installation failed (%s)." % e)
    still = []
    importlib.invalidate_caches()
    for mod, pipname, required in missing:
        try:
            importlib.import_module(mod)
        except ImportError:
            still.append((mod, pipname, required))
    if still:
        print("\nPlease install manually and re-run:\n  %s -m pip install %s" % (sys.executable, " ".join(p for _, p, _ in still)))
        if any(r for _, _, r in still):
            return False
    return True


def check_external_tools(proceed_without):
    from tfr import external
    status = external.tool_status()
    print("External tools:")
    for name, path in status.items():
        info = external.TOOL_INFO[name]
        print("  %-13s %s" % (name, path or ("MISSING (%s)" % ("required" if info["required"] else "optional"))))
    missing = external.missing_required()
    if missing:
        print("\nRequired external tool(s) not found: %s\n" % ", ".join(missing))
        print(external.missing_report())
        print("\nInstall the tool(s) above (and make sure the folder is on PATH or in one of the standard\n"
              "install locations), then re-run this script.")
        if not proceed_without:
            print("To run anyway with reduced capability use:  --proceed-without-tools")
            return False
        print("Continuing with reduced capability (--proceed-without-tools).")
    return True


# --------------------------------------------------------------------------
# naming helpers
# --------------------------------------------------------------------------
def unique_dir(path):
    if not os.path.exists(path):
        return path
    i = 1
    while True:
        cand = "%s(%d)" % (path, i)
        if not os.path.exists(cand):
            return cand
        i += 1


def repaired_name(name):
    return "[REPAIRED]-" + name


FORMAT_LABEL = {"ttf": "TrueType", "otf": "OpenType (CFF)", "ttc": "TrueType/OpenType Collection",
                "pfb": "Type 1", "pfa": "Type 1 (ASCII)", "fon": "Windows .fon", "fnt": "Windows .fnt"}
FORMAT_EXT = {"ttf": ".ttf", "otf": ".otf", "ttc": ".ttc", "pfb": ".pfb", "pfa": ".pfa", "fon": ".fon", "fnt": ".fnt"}


# mapping from internal format key to user-visible type folder name for --sort-st/ts
FORMAT_TO_TYPE = {
    "ttf": "TrueType", "otf": "OpenType",
    "ttc": "TrueType_Collection",   # may be refined to OpenType_Collection per file
    "pfb": "Type_1", "pfa": "Type_1",
    "fon": "Raster", "fnt": "Raster",
    # formats below reach sorting only as skipped/unrecoverable originals
    "afm": "Type_1", "pfm": "Type_1",
    "woff": "Web_Font", "woff2": "Web_Font", "eot": "Web_Font", "dfont": "Mac_dfont",
    "unknown": "Unknown",   # no recognisable font structure or extension (e.g. zero-byte files)
}


def _font_type_for_row(row):
    """Return the type-folder name for a result row."""
    fmt = row["format"]
    if fmt == "ttc":
        # Distinguish TrueType vs OpenType collection by checking the original file
        # for CFF/CFF2 tables.  The outputs field lists what was written; if the file
        # extension is .otc we know it is OpenType.
        out = row.get("outputs", "")
        if ".otc" in out.lower():
            return "OpenType_Collection"
        # Try to peek at the source file for OTTO signatures inside the TTC
        try:
            with open(row["file"], "rb") as f:
                head = f.read(64)
            # TTC header: numFonts at offset 8 (uint32 BE), then offset table
            import struct
            n = struct.unpack_from(">I", head, 8)[0]
            for i in range(min(n, 16)):
                off = struct.unpack_from(">I", head, 12 + 4 * i)[0]
                with open(row["file"], "rb") as f:
                    f.seek(off)
                    tag = f.read(4)
                if tag == b"OTTO":
                    return "OpenType_Collection"
        except Exception:
            pass
        return "TrueType_Collection"
    return FORMAT_TO_TYPE.get(fmt, "Unknown")



def collect_companions(src_path):
    base = os.path.splitext(src_path)[0]
    comp = {}
    d = os.path.dirname(src_path) or "."
    stem = os.path.basename(base).lower()
    try:
        listing = os.listdir(d)
    except OSError:
        listing = []
    for fn in listing:
        s, e = os.path.splitext(fn)
        if s.lower() == stem and e.lower() in (".afm", ".pfm"):
            try:
                with open(os.path.join(d, fn), "rb") as f:
                    comp[e.lower()[1:]] = (fn, f.read())
            except OSError:
                pass
    return comp


# --------------------------------------------------------------------------
# worker
# --------------------------------------------------------------------------
_OPTS = None


def _init_worker(opt_dict):
    global _OPTS
    from tfr import pipeline
    _OPTS = pipeline.Options(**opt_dict)


def _work(job):
    """job = (src_path, rel_out_dir, out_name, companion-lookup?)"""
    from tfr import pipeline
    src, rel_dir, out_name, want_comp = job
    comp = collect_companions(src) if want_comp else {}
    if comp:
        stem = os.path.splitext(out_name)[0]
        if "afm" in comp:
            comp["afm_name"] = stem + ".afm"
        if "pfm" in comp:
            comp["pfm_name"] = stem + ".pfm"
    t0 = time.time()
    res = pipeline.repair_file(src, out_name, _OPTS, comp)
    row = res.as_row()
    row["seconds"] = round(time.time() - t0, 1)
    row["rel_dir"] = rel_dir
    files = [(n, b) for n, b in res.outputs + res.companions]
    return row, files


def write_outputs(dest_root, row, files, src_path, unrecoverable_dir="Unrecoverable"):
    rel_dir = row["rel_dir"]
    status = row["status"]
    if status in ("unrecoverable", "skipped") or not files:
        tgt_dir = os.path.join(dest_root, unrecoverable_dir if status != "skipped" else "Skipped", rel_dir)
        os.makedirs(tgt_dir, exist_ok=True)
        try:
            with open(src_path, "rb") as fi, open(os.path.join(tgt_dir, os.path.basename(src_path)), "wb") as fo:
                fo.write(fi.read())
        except OSError as e:
            row["error"] += " | copy failed: %s" % e
        return
    tgt_dir = os.path.join(dest_root, rel_dir)
    if status == "failed":
        tgt_dir = os.path.join(dest_root, "Failed-verification", rel_dir)
    os.makedirs(tgt_dir, exist_ok=True)
    for name, data in files:
        with open(os.path.join(tgt_dir, name), "wb") as fo:
            fo.write(data)


# --------------------------------------------------------------------------
# modes
# --------------------------------------------------------------------------

def sort_outputs(dst, rows, mode):
    """Re-arrange the output tree under *dst* according to *mode*.

    mode is one of: "s" (by status), "st" (status/type), "ts" (type/status).
    Every file written by write_outputs is moved into the new hierarchy; the
    old folders (Unrecoverable\, Skipped\, Failed-verification\, source
    sub-folders) are removed once empty.  Only folders that end up non-empty
    are created.

    The files are first collected in a staging folder and the old tree is
    pruned before the staging folder is renamed into place.  This matters on
    Windows, where the file system is case-insensitive: creating "skipped\"
    while the pre-sort "Skipped\" still exists would silently reuse the old
    folder (and its capitalisation), and a source sub-folder called "raster\"
    would swallow the "Raster\" type folder the same way.
    """
    import shutil
    layout = {"s": "status", "st": "status/type", "ts": "type/status"}[mode]
    stage = os.path.join(dst, "__sorting__")
    if os.path.exists(stage):
        shutil.rmtree(stage)
    moved = 0
    for row in rows:
        status = row["status"]
        ftype = _font_type_for_row(row)
        rel_dir = row["rel_dir"]
        if status in ("unrecoverable", "skipped"):
            old_sub = os.path.join("Unrecoverable" if status != "skipped" else "Skipped", rel_dir)
            names = [os.path.basename(row["file"])]
        elif status == "failed":
            old_sub = os.path.join("Failed-verification", rel_dir)
            names = [n.strip() for n in row.get("outputs", "").split("; ") if n.strip()]
        else:
            old_sub = rel_dir
            names = [n.strip() for n in row.get("outputs", "").split("; ") if n.strip()]
        new_dir = os.path.join(stage, _sort_subdir(mode, status, ftype))
        for name in names:
            old_path = os.path.join(dst, old_sub, name)
            if not os.path.isfile(old_path):
                continue
            os.makedirs(new_dir, exist_ok=True)
            final = os.path.join(new_dir, name)
            if os.path.exists(final):       # same file name from two source sub-folders
                base, ext = os.path.splitext(final)
                c = 2
                while os.path.exists(final):
                    final = "%s (%d)%s" % (base, c, ext)
                    c += 1
            shutil.move(old_path, final)
            moved += 1
    # prune the old tree (everything except the staging folder and the reports)
    for entry in os.listdir(dst):
        p = os.path.join(dst, entry)
        if p != stage and os.path.isdir(p):
            _remove_empty_dirs(p)
    # rename the staged top-level folders into place
    for entry in sorted(os.listdir(stage)):
        src_p = os.path.join(stage, entry)
        dst_p = os.path.join(dst, entry)
        if os.path.exists(dst_p):           # left-over non-empty folder of the same name: merge
            _merge_tree(src_p, dst_p)
        else:
            os.rename(src_p, dst_p)
    shutil.rmtree(stage, ignore_errors=True)
    print("Sorted %d files into %s layout" % (moved, layout))


def _remove_empty_dirs(path):
    """Remove *path* if it (recursively) contains no files.  Returns True if removed."""
    try:
        entries = os.listdir(path)
    except OSError:
        return False
    for e in entries:
        p = os.path.join(path, e)
        if os.path.isdir(p):
            _remove_empty_dirs(p)
    try:
        if not os.listdir(path):
            os.rmdir(path)
            return True
    except OSError:
        pass
    return False


def _merge_tree(src_dir, dst_dir):
    import shutil
    for root, dirs, files in os.walk(src_dir):
        rel = os.path.relpath(root, src_dir)
        tgt = dst_dir if rel == "." else os.path.join(dst_dir, rel)
        os.makedirs(tgt, exist_ok=True)
        for f in files:
            final = os.path.join(tgt, f)
            if os.path.exists(final):
                base, ext = os.path.splitext(final)
                c = 2
                while os.path.exists(final):
                    final = "%s (%d)%s" % (base, c, ext)
                    c += 1
            shutil.move(os.path.join(root, f), final)
    shutil.rmtree(src_dir, ignore_errors=True)


def _sort_subdir(mode, status, ftype):
    """Return the relative subdirectory for a given sort mode."""
    if mode == "s":
        return status
    elif mode == "st":
        return os.path.join(status, ftype)
    elif mode == "ts":
        return os.path.join(ftype, status)
    return ""

def run_folder(src, dst, args, opt_dict):
    src = os.path.abspath(src)
    if dst is None:
        dst = os.path.join(os.getcwd(), "Repaired")
    dst = unique_dir(os.path.abspath(dst))
    os.makedirs(dst)
    print("Source:      %s" % src)
    print("Destination: %s" % dst)
    jobs = []
    seen_stems = set()
    for root, dirs, files in os.walk(src):
        dirs.sort()
        rel = os.path.relpath(root, src)
        rel = "" if rel == "." else rel
        for fn in sorted(files):
            ext = os.path.splitext(fn)[1].lower()
            if ext not in FONT_EXTS and ext != "":
                continue
            full = os.path.join(root, fn)
            if ext in (".afm", ".pfm"):
                # only process standalone metrics files that have no font next to them
                stem = os.path.splitext(full)[0].lower()
                if any(os.path.exists(stem_f) for stem_f in (stem + ".pfb", stem + ".pfa", stem + ".PFB", stem + ".PFA")):
                    continue
                if any(os.path.splitext(f2)[0].lower() == os.path.basename(stem) and os.path.splitext(f2)[1].lower() in (".pfb", ".pfa") for f2 in files):
                    continue
            jobs.append((full, rel, fn, ext in (".pfb", ".pfa")))
    print("Fonts found: %d" % len(jobs))
    rows = process_jobs(jobs, dst, args, opt_dict)
    write_reports(dst, rows, src)
    if args.sort_mode:
        sort_outputs(dst, rows, args.sort_mode)
    return dst


def process_jobs(jobs, dst, args, opt_dict):
    rows = []
    n = len(jobs)
    t0 = time.time()
    workers = max(1, min(args.jobs, multiprocessing.cpu_count(), 8))
    done = 0

    def handle(result):
        row, files = result
        src_path = row["file"]
        write_outputs(dst, row, files, src_path)
        rows.append(row)

    if workers == 1 or n <= 2:
        _init_worker(opt_dict)
        for job in jobs:
            handle(_work(job))
            done += 1
            progress(rows[-1], done, n, args.verbose)
    else:
        ctx = multiprocessing.get_context("spawn")
        with ctx.Pool(workers, initializer=_init_worker, initargs=(opt_dict,), maxtasksperchild=50) as pool:
            for result in pool.imap_unordered(_work, jobs, chunksize=1):
                handle(result)
                done += 1
                progress(rows[-1], done, n, args.verbose)
    print("\nProcessed %d files in %.0f s" % (n, time.time() - t0))
    return rows


def progress(row, done, n, verbose):
    name = os.path.basename(row["file"])
    g = ""
    if row["glyphs_total"]:
        g = " %d/%d glyphs" % (row["glyphs_kept"], row["glyphs_total"])
    msg = "[%d/%d] %-13s %-5s%s  %s" % (done, n, row["status"].upper(), row["format"], g, name)
    if row["status"] in ("partial", "unrecoverable", "failed", "skipped") or verbose:
        msg += "\n        " + (row["error"] or row["notes"][:300])
    try:
        print(msg)
    except UnicodeEncodeError:
        print(msg.encode("ascii", "replace").decode("ascii"))


CSV_FIELDS = ["file", "format", "status", "glyphs_kept", "glyphs_total", "seconds", "methods", "verification",
              "hinting", "outputs", "error", "notes"]


def write_reports(dst, rows, src_label):
    from collections import Counter
    csv_path = os.path.join(dst, "repair_report.csv")
    with open(csv_path, "w", newline="", encoding="utf-8", errors="replace") as f:
        w = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        w.writeheader()
        for r in sorted(rows, key=lambda r: r["file"]):
            w.writerow(r)
    by_status = Counter(r["status"] for r in rows)
    by_fmt = Counter((r["format"], r["status"]) for r in rows)
    lines = ["total_font_repair report", "source: %s" % src_label, "destination: %s" % dst,
             "date: %s" % time.strftime("%Y-%m-%d %H:%M:%S"), "", "Totals: %d files" % len(rows)]
    for st in ("repaired", "ok", "partial", "failed", "unrecoverable", "skipped"):
        lines.append("  %-14s %d" % (st, by_status.get(st, 0)))
    lines.append("")
    lines.append("By format:")
    fmts = sorted(set(f for f, _ in by_fmt))
    for fm in fmts:
        parts = ", ".join("%s %d" % (st, by_fmt[(fm, st)]) for st in ("repaired", "ok", "partial", "failed", "unrecoverable", "skipped") if by_fmt.get((fm, st)))
        lines.append("  %-6s %s" % (fm, parts))
    lines.append("")
    lines.append("Status meaning:")
    lines.append("  repaired      - problems found and fixed; output passed all verification checks")
    lines.append("  ok            - no problems found; file rewritten with a normalised table directory and copied")
    lines.append("  partial       - repaired, but some glyphs/resources could not be recovered (see glyph counts)")
    lines.append("  failed        - best-effort output written to Failed-verification\\ but a verifier still rejects it")
    lines.append("  unrecoverable - no usable font structure; original copied to Unrecoverable\\")
    lines.append("  skipped       - not a Windows-installable format (woff/woff2/eot/dfont), or an .afm/.pfm with no .pfb/.pfa beside it; copied to Skipped\\")
    lines.append("")
    lines.append("Per-file log:")
    for r in sorted(rows, key=lambda r: r["file"]):
        lines.append("")
        lines.append("%s  [%s] %s  glyphs %s/%s  %.1fs" % (r["file"], r["format"], r["status"].upper(), r["glyphs_kept"], r["glyphs_total"], r["seconds"]))
        if r["methods"]:
            lines.append("    methods: %s" % r["methods"])
        if r["verification"]:
            lines.append("    verification: %s" % r["verification"])
        if r["error"]:
            lines.append("    result: %s" % r["error"])
        for note in r["notes"].split(" | "):
            if note.strip():
                lines.append("    - %s" % note.strip())
    with open(os.path.join(dst, "repair_log.txt"), "w", encoding="utf-8", errors="replace") as f:
        f.write("\n".join(lines) + "\n")
    print("\n".join(lines[:8 + len(fmts) + 2]))
    print("\nReports: %s\n         %s" % (csv_path, os.path.join(dst, "repair_log.txt")))


def run_single(src, dst, args, opt_dict):
    from tfr import pipeline
    src = os.path.abspath(src)
    with open(src, "rb") as f:
        head = f.read(65536)
    fmt = pipeline.detect_format(head, src)
    src_dir = os.path.dirname(src)
    if dst is None:
        out_dir = src_dir
        out_name = repaired_name(os.path.basename(src))
    else:
        dst = os.path.abspath(dst)
        if os.path.isdir(dst):
            out_dir = dst
            out_name = repaired_name(os.path.basename(src))
        else:
            out_dir = os.path.dirname(dst) or src_dir
            out_name = os.path.basename(dst)
    if fmt in FORMAT_EXT:
        want = FORMAT_EXT[fmt]
        if os.path.splitext(out_name)[1].lower() != want and os.path.splitext(out_name)[1].lower() not in ((".otc",) if fmt == "ttc" else ()):
            print("Source file is %s - Repaired font files will be %s (no format conversion is performed)."
                  % (FORMAT_LABEL[fmt], FORMAT_LABEL[fmt]))
            out_name = os.path.splitext(out_name)[0] + want
    os.makedirs(out_dir, exist_ok=True)
    _init_worker(opt_dict)
    row, files = _work((src, "", out_name, fmt in ("pfb", "pfa")))
    if row["status"] in ("unrecoverable", "skipped") or not files:
        print("%s: %s - %s" % (os.path.basename(src), row["status"].upper(), row["error"]))
        for note in row["notes"].split(" | "):
            if note.strip():
                print("  - " + note.strip())
        return 1
    for name, data in files:
        p = os.path.join(out_dir, name)
        with open(p, "wb") as f:
            f.write(data)
        print("wrote %s" % p)
    print("%s: %s  glyphs %s/%s  (%s)" % (os.path.basename(src), row["status"].upper(), row["glyphs_kept"], row["glyphs_total"], row["verification"]))
    print("  methods: %s" % row["methods"])
    if row["error"]:
        print("  " + row["error"])
    for note in row["notes"].split(" | "):
        if note.strip():
            print("  - " + note.strip())
    return 0 if row["status"] in ("repaired", "ok", "partial") else 2


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                 allow_abbrev=False)
    ap.add_argument("source", nargs="?", help="font file or folder")
    ap.add_argument("destination", nargs="?", help="destination folder (folder mode) or file name (file mode)")
    ap.add_argument("--proceed-without-tools", action="store_true", help="run even if required external tools (FontForge) are missing")
    ap.add_argument("--no-fontforge", action="store_true", help="do not use FontForge even if installed")
    ap.add_argument("--no-ots", action="store_true", help="skip the OTS sanitizer check/strategy")
    ap.add_argument("--no-pip-install", action="store_true", help="do not auto-install missing Python packages")
    ap.add_argument("--strip-hints", action="store_true", help="always remove TrueType hinting instructions")
    ah = ap.add_mutually_exclusive_group()
    ah.add_argument("--autohint", action="store_const", const="bad", dest="autohint", default=None,
                    help="auto-hint TrueType fonts that have NO hinting or demonstrably DEFECTIVE hinting with ttfautohint; "
                         "fonts whose existing hinting passes the render check are left untouched (needs ttfautohint)")
    ah.add_argument("--autohint-missing", action="store_const", const="missing", dest="autohint",
                    help="auto-hint only TrueType fonts that have no hinting at all")
    ah.add_argument("--autohint-all", action="store_const", const="all", dest="autohint",
                    help="replace the hinting of EVERY TrueType font with ttfautohint output")
    ap.add_argument("--jobs", type=int, default=min(8, multiprocessing.cpu_count()), help="parallel workers (folder mode)")
    ap.add_argument("--keep-long-fontnames", action="store_true",
                    help="do not shorten Type 1 /FontName values longer than 31 characters (Windows will refuse to install such fonts)")
    ap.add_argument("--install-tools", action="store_true",
                    help="download portable Windows builds of the optional tools (t1utils, ttfautohint) into the tools\\ folder next to this script")
    sg = ap.add_mutually_exclusive_group()
    sg.add_argument("--sort-s", action="store_const", const="s", dest="sort_mode", default=None,
                    help="sort output by status (repaired/ok/partial/failed/unrecoverable/skipped)")
    sg.add_argument("--sort-st", action="store_const", const="st", dest="sort_mode",
                    help="sort output by status, then font type (TrueType/OpenType/TrueType_Collection/OpenType_Collection/Type_1/Raster)")
    sg.add_argument("--sort-ts", action="store_const", const="ts", dest="sort_mode",
                    help="sort output by font type, then status (two-tier)")
    ap.add_argument("--verbose", "-v", action="store_true",
                    help="print the repair notes for every file on the console (by default only partial/failed/unrecoverable files show them)")
    args = ap.parse_args(argv)

    import platform
    import struct
    print("total_font_repair - Python %s (%d-bit) on %s %s %s" % (
        sys.version.split()[0], struct.calcsize("P") * 8, platform.system(), platform.release(),
        platform.machine() or platform.architecture()[0]))
    if sys.version_info < (3, 9):
        print("Python 3.9 or newer is required.")
        return 3
    if not check_python_deps(auto_install=not args.no_pip_install):
        return 3
    if args.install_tools:
        from tfr import external
        print("Installing optional tools into %s" % external.TOOLS_DIR)
        failed = external.install_tools()
        if failed:
            print("Could not install: %s - download them manually (links below) or re-run --install-tools later." % ", ".join(failed))
        print()
    if not check_external_tools(args.proceed_without_tools):
        return 3
    if not args.source:
        if args.install_tools:
            return 0
        ap.print_usage()
        print("error: a source font file or folder is required")
        return 2
    if not os.path.exists(args.source):
        print("Source not found: %s" % args.source)
        return 3
    opt_dict = dict(use_ots=not args.no_ots, use_fontforge=not args.no_fontforge, strip_hints=args.strip_hints,
                    autohint=args.autohint, verbose=args.verbose,
                    keep_long_fontnames=args.keep_long_fontnames)
    if os.path.isdir(args.source):
        run_folder(args.source, args.destination, args, opt_dict)
        return 0
    return run_single(args.source, args.destination, args, opt_dict)


if __name__ == "__main__":
    multiprocessing.freeze_support()
    sys.exit(main())
