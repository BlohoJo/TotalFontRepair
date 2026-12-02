"""
Discovery of and wrappers around external command line tools:
FontForge (fontforge / ffpython), t1utils (t1disasm, t1asm, t1binary, t1ascii),
ttfautohint, OTS (ots-sanitize, also available as the pip module `ots`),
AFDKO (tx, spot) and the pip-installed python modules.
"""
import glob
import json
import os
import shutil
import subprocess
import sys
import tempfile

IS_WINDOWS = sys.platform.startswith("win")
HERE = os.path.dirname(os.path.abspath(__file__))
FF_WORKER = os.path.join(HERE, "ff_worker.py")

TOOLS_DIR = os.path.join(os.path.dirname(HERE), "tools")   # <script folder>\tools - filled by --install-tools
T1UTILS_PATHS = [os.path.join(TOOLS_DIR, "t1utils", "bin"), os.path.join(TOOLS_DIR, "t1utils"),
                 r"C:\Program Files\t1utils", r"C:\Program Files (x86)\t1utils", r"C:\t1utils", r"C:\Tools\t1utils",
                 r"C:\Program Files (x86)\GnuWin32\bin", r"C:\Program Files\GnuWin32\bin",
                 r"C:\msys64\mingw64\bin", r"C:\msys64\usr\bin", r"C:\cygwin64\bin", r"C:\cygwin\bin"]
T1UTILS_URL = ("https://sourceforge.net/projects/gnuwin32/files/t1utils/1.34/t1utils-1.34-bin.zip/download\n"
               "%s(download page: https://gnuwin32.sourceforge.net/packages/t1utils.htm ; newer builds via MSYS2:\n"
               "%s pacman -S mingw-w64-x86_64-t1utils ; or run:  python total_font_repair.py --install-tools)" % (" " * 25, " " * 25))

# Portable tools that --install-tools can fetch and unpack into TOOLS_DIR (Windows only)
AUTO_INSTALL = {
    "t1utils": {
        "url": "https://downloads.sourceforge.net/project/gnuwin32/t1utils/1.34/t1utils-1.34-bin.zip",
        "kind": "zip", "subdir": "t1utils", "check": os.path.join("bin", "t1disasm.exe"),
        "tools": ["t1disasm", "t1asm", "t1binary"],
    },
    "ttfautohint": {
        "url": "https://downloads.sourceforge.net/project/freetype/ttfautohint/1.8.4/ttfautohint-1.8.4-win32.7z",
        "kind": "7z", "subdir": "ttfautohint", "check": "ttfautohint.exe",
        "tools": ["ttfautohint"],
    },
}

TOOL_INFO = {
    "fontforge": {
        "required": True,
        "exe": ["fontforge.exe", "ffpython.exe", "fontforge"],
        "win_paths": [r"C:\Program Files (x86)\FontForgeBuilds\bin", r"C:\Program Files\FontForgeBuilds\bin",
                      r"C:\FontForgeBuilds\bin", r"%LOCALAPPDATA%\Programs\FontForgeBuilds\bin",
                      r"%ProgramFiles%\FontForge\bin", r"%ProgramFiles(x86)%\FontForge\bin"],
        "url": "https://fontforge.org/en-US/downloads/windows/  (installer: FontForge-20xx-Windows.exe)",
        "purpose": "open/regenerate fonts the Python tools cannot, last-resort salvage, MM Type 1 instancing, independent validation",
    },
    "t1disasm": {
        "required": False,
        "exe": ["t1disasm.exe", "t1disasm"],
        "win_paths": T1UTILS_PATHS,
        "url": T1UTILS_URL,
        "purpose": "independent Type 1 charstring disassembly check",
    },
    "t1asm": {"required": False, "exe": ["t1asm.exe", "t1asm"], "win_paths": T1UTILS_PATHS,
              "url": T1UTILS_URL, "purpose": "re-assemble Type 1 fonts"},
    "t1binary": {"required": False, "exe": ["t1binary.exe", "t1binary"], "win_paths": T1UTILS_PATHS,
                 "url": T1UTILS_URL, "purpose": "PFA -> PFB conversion cross-check"},
    "ttfautohint": {
        "required": False,
        "exe": ["ttfautohint.exe", "ttfautohint"],
        "win_paths": [os.path.join(TOOLS_DIR, "ttfautohint"), r"C:\Program Files\ttfautohint", r"C:\Program Files (x86)\ttfautohint", r"C:\ttfautohint"],
        "url": "https://sourceforge.net/projects/freetype/files/ttfautohint/1.8.4/ttfautohint-1.8.4-win32.7z/download\n"
               "%s(download page: https://freetype.org/ttfautohint/#download ; or run:  python total_font_repair.py --install-tools)" % (" " * 25),
        "purpose": "optional auto-hinting of TrueType fonts that have no / defective hinting (--autohint)",
    },
    "tx": {
        "required": False,
        "exe": ["tx.exe", "tx"],
        "win_paths": [],
        "url": "pip install afdko   (Adobe Font Development Kit for OpenType; includes tx/spot/makeotf)",
        "purpose": "alternative CFF parser/rewriter for OpenType-CFF fonts fontTools cannot read",
    },
    "ots-sanitize": {
        "required": False,
        "exe": ["ots-sanitize.exe", "ots-sanitize"],
        "win_paths": [],
        "url": "pip install opentype-sanitizer   (ships ots-sanitize.exe inside site-packages\\ots\\ - found automatically)",
        "purpose": "OpenType Sanitizer - strict validation and conservative rewrite",
    },
}

_cache = {}


def _expand(p):
    return os.path.expandvars(p)


def find_tool(name):
    """Return the full path of an external tool or None."""
    if name in _cache:
        return _cache[name]
    info = TOOL_INFO.get(name, {"exe": [name], "win_paths": []})
    found = None
    for exe in info["exe"]:
        p = shutil.which(exe)
        if p:
            found = p
            break
    if not found:
        for d in info.get("win_paths", []):
            d = _expand(d)
            for exe in info["exe"]:
                p = os.path.join(d, exe)
                if os.path.isfile(p):
                    found = p
                    break
            if found:
                break
    if not found and IS_WINDOWS and name == "fontforge":
        for pat in (r"C:\Program Files*\FontForge*\bin\fontforge.exe", r"C:\Program Files*\FontForge*\bin\ffpython.exe"):
            hits = glob.glob(pat)
            if hits:
                found = hits[0]
                break
    if not found and name == "ots-sanitize":
        try:
            import ots  # type: ignore
            d = os.path.dirname(os.path.abspath(ots.__file__))
            cands = []
            exe = getattr(ots, "OTS_SANITIZE", None)
            if exe:
                cands += [str(exe), str(exe) + ".exe"]   # the module's constant has no .exe suffix on Windows
            cands += [os.path.join(d, "ots-sanitize.exe"), os.path.join(d, "ots-sanitize")]
            for c in cands:
                if os.path.isfile(c):
                    found = c
                    break
        except Exception:  # noqa
            pass
    if not found and name == "fontforge":
        # The python module itself (e.g. system python with python3-fontforge)
        for py in ("/usr/bin/python3", sys.executable):
            try:
                r = subprocess.run([py, "-c", "import fontforge"], capture_output=True, timeout=30)
                if r.returncode == 0:
                    found = py + " (python module)"
                    break
            except Exception:  # noqa
                pass
    _cache[name] = found
    return found


def tool_status():
    """{name: path-or-None}"""
    return {name: find_tool(name) for name in TOOL_INFO}


def missing_required():
    return [n for n, i in TOOL_INFO.items() if i["required"] and not find_tool(n)]


def missing_report():
    lines = []
    for name, info in TOOL_INFO.items():
        if find_tool(name):
            continue
        lines.append("  %-13s %s\n%s   download: %s\n%s   used for: %s" % (
            name, "(REQUIRED)" if info["required"] else "(optional)", " " * 15, info["url"], " " * 15, info["purpose"]))
    return "\n".join(lines)


# --------------------------------------------------------------------------
# FontForge
# --------------------------------------------------------------------------
def _ff_command(args):
    ff = find_tool("fontforge")
    if not ff:
        return None
    if ff.endswith("(python module)"):
        py = ff.split(" ")[0]
        return [py, FF_WORKER] + list(args)
    base = os.path.basename(ff).lower()
    if base.startswith("ffpython"):
        return [ff, FF_WORKER] + list(args)
    return [ff, "-lang=py", "-script", FF_WORKER] + list(args)


def fontforge_available():
    return find_tool("fontforge") is not None


def run_fontforge(args, timeout=180):
    """Run ff_worker.py with the given args; returns parsed JSON dict or {'error':...}."""
    cmd = _ff_command(args)
    if cmd is None:
        return {"error": "fontforge not available"}
    env = dict(os.environ)
    env.setdefault("LANG", "C.UTF-8")
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        return {"error": "fontforge timed out after %ds" % timeout}
    except Exception as e:  # noqa
        return {"error": "fontforge failed to start: %s" % e}
    out = r.stdout.decode("utf-8", "replace")
    # the JSON result is on the last line starting with the marker
    for line in reversed(out.splitlines()):
        if line.startswith("@@TFR@@"):
            try:
                return json.loads(line[7:])
            except Exception:  # noqa
                break
    err = r.stderr.decode("utf-8", "replace")
    return {"error": "fontforge produced no result (rc=%s): %s" % (r.returncode, (err or out)[-400:])}


def fontforge_validate(path, timeout=180):
    return run_fontforge(["validate", path], timeout=timeout)


def fontforge_regenerate(src, dst, fmt_hint="", timeout=300, keep_hints=True):
    return run_fontforge(["regen", src, dst, fmt_hint, "1" if keep_hints else "0"], timeout=timeout)


def fontforge_mm_instance(src, dst, timeout=300):
    return run_fontforge(["mminstance", src, dst], timeout=timeout)


# --------------------------------------------------------------------------
# OTS
# --------------------------------------------------------------------------
def ots_sanitize(data, timeout=120):
    """Returns (ok, output_bytes_or_None, messages)."""
    try:
        import ots  # noqa
    except ImportError:
        ots = None
    tmpdir = tempfile.mkdtemp(prefix="tfr_ots_")
    src = os.path.join(tmpdir, "in.bin")
    dst = os.path.join(tmpdir, "out.bin")
    with open(src, "wb") as f:
        f.write(data)
    try:
        if ots is not None:
            # ots.sanitize() wraps subprocess.Popen; run it through subprocess.run
            # ourselves so that we get a timeout.
            exe = getattr(ots, "executable", None)
            try:
                from ots import OTS_SANITIZE  # type: ignore
                exe = OTS_SANITIZE
            except Exception:  # noqa
                pass
            if exe is None:
                r = ots.sanitize(src, dst, capture_output=True)
            else:
                r = subprocess.run([str(exe), src, dst], capture_output=True, timeout=timeout)
        else:
            exe = find_tool("ots-sanitize")
            if not exe:
                return None, None, "ots not available"
            r = subprocess.run([exe, src, dst], capture_output=True, timeout=timeout)
        msg = (r.stderr or b"").decode("utf-8", "replace") + (r.stdout or b"").decode("utf-8", "replace")
        if r.returncode == 0 and os.path.exists(dst) and os.path.getsize(dst) > 0:
            with open(dst, "rb") as f:
                return True, f.read(), msg
        return False, None, msg
    except Exception as e:  # noqa
        return None, None, "ots error: %s" % e
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# --------------------------------------------------------------------------
# t1utils / ttfautohint / tx
# --------------------------------------------------------------------------
def t1disasm_check(path, timeout=60):
    exe = find_tool("t1disasm")
    if not exe:
        return None, "t1disasm not available"
    try:
        r = subprocess.run([exe, path], capture_output=True, timeout=timeout)
    except Exception as e:  # noqa
        return None, str(e)
    err = r.stderr.decode("utf-8", "replace").strip()
    return (r.returncode == 0 and not err), err


def t1utils_roundtrip(data, out_kind="pfb", timeout=120):
    """t1disasm | t1asm (-b for PFB): an independent re-serialisation of a Type 1 font.
    Returns (bytes or None, message)."""
    dis = find_tool("t1disasm")
    asm = find_tool("t1asm")
    if not dis or not asm:
        return None, "t1utils not available"
    tmpdir = tempfile.mkdtemp(prefix="tfr_t1u_")
    src = os.path.join(tmpdir, "in.pfb")
    raw = os.path.join(tmpdir, "font.raw")
    dst = os.path.join(tmpdir, "out." + out_kind)
    try:
        with open(src, "wb") as f:
            f.write(data)
        r = subprocess.run([dis, src, raw], capture_output=True, timeout=timeout)
        if r.returncode != 0 or not os.path.exists(raw) or os.path.getsize(raw) == 0:
            return None, "t1disasm: " + r.stderr.decode("utf-8", "replace")[-200:]
        args = [asm, "-b" if out_kind == "pfb" else "-a", raw, dst]
        r = subprocess.run(args, capture_output=True, timeout=timeout)
        if r.returncode != 0 or not os.path.exists(dst) or os.path.getsize(dst) == 0:
            return None, "t1asm: " + r.stderr.decode("utf-8", "replace")[-200:]
        with open(dst, "rb") as f:
            return f.read(), r.stderr.decode("utf-8", "replace").strip()
    except Exception as e:  # noqa
        return None, str(e)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def ttfautohint(data, timeout=300, symbol=False, ignore_restrictions=False):
    exe = find_tool("ttfautohint")
    if not exe:
        return None, "ttfautohint not available"
    tmpdir = tempfile.mkdtemp(prefix="tfr_tah_")
    src = os.path.join(tmpdir, "in.ttf")
    dst = os.path.join(tmpdir, "out.ttf")
    try:
        with open(src, "wb") as f:
            f.write(data)
        cmd = [exe, "--windows-compatibility", "--ttfa-table", "--hinting-range-min=8", "--hinting-range-max=50"]
        if symbol:
            cmd.append("--symbol")
        if ignore_restrictions:
            cmd.append("--ignore-restrictions")
        r = subprocess.run(cmd + [src, dst], capture_output=True, timeout=timeout)
        if r.returncode == 0 and os.path.exists(dst):
            with open(dst, "rb") as f:
                return f.read(), ""
        return None, r.stderr.decode("utf-8", "replace")[-300:]
    except Exception as e:  # noqa
        return None, str(e)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def tx_rewrite_cff(data, timeout=300):
    """Use AFDKO tx to round-trip an OTF through its CFF parser; returns bytes or None."""
    exe = find_tool("tx")
    if not exe:
        return None, "tx not available"
    tmpdir = tempfile.mkdtemp(prefix="tfr_tx_")
    src = os.path.join(tmpdir, "in.otf")
    dst = os.path.join(tmpdir, "out.cff")
    try:
        with open(src, "wb") as f:
            f.write(data)
        r = subprocess.run([exe, "-cff", "+S", "+b", src, dst], capture_output=True, timeout=timeout)
        if r.returncode == 0 and os.path.exists(dst) and os.path.getsize(dst) > 0:
            with open(dst, "rb") as f:
                return f.read(), ""
        return None, r.stderr.decode("utf-8", "replace")[-300:]
    except Exception as e:  # noqa
        return None, str(e)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# --------------------------------------------------------------------------
# --install-tools : fetch portable Windows builds of the optional tools
# --------------------------------------------------------------------------
def _extract_7z(archive, dest, log, key):
    try:
        import py7zr  # type: ignore
    except ImportError:
        log("  %-12s installing py7zr (needed to unpack .7z) ..." % key)
        subprocess.run([sys.executable, "-m", "pip", "install", "--quiet", "py7zr"], check=False)
        try:
            import importlib
            importlib.invalidate_caches()
            import py7zr  # type: ignore
        except ImportError:
            py7zr = None
    if py7zr is not None:
        with py7zr.SevenZipFile(archive, mode="r") as z:
            z.extractall(dest)
        return
    # fall back to a 7-Zip command line if one is installed
    for exe in ("7z", "7za", r"C:\Program Files\7-Zip\7z.exe", r"C:\Program Files (x86)\7-Zip\7z.exe"):
        path = shutil.which(exe) if not os.path.isabs(exe) else (exe if os.path.isfile(exe) else None)
        if path:
            subprocess.run([path, "x", "-y", "-o" + dest, archive], check=True, capture_output=True)
            return
    raise RuntimeError("cannot unpack .7z: pip install py7zr  (or install 7-Zip from https://www.7-zip.org/)")


def install_tools(log=print):
    """Download + unpack t1utils and ttfautohint into TOOLS_DIR.  Returns list of failures."""
    import urllib.request
    import zipfile
    failures = []
    os.makedirs(TOOLS_DIR, exist_ok=True)
    for key, info in AUTO_INSTALL.items():
        dest = os.path.join(TOOLS_DIR, info["subdir"])
        if os.path.isfile(os.path.join(dest, info["check"])):
            log("  %-12s already present in %s" % (key, dest))
            continue
        log("  %-12s downloading %s" % (key, info["url"]))
        tmp = os.path.join(TOOLS_DIR, "download." + info["kind"])
        try:
            req = urllib.request.Request(info["url"], headers={"User-Agent": "Wget/1.21 (total_font_repair)"})
            with urllib.request.urlopen(req, timeout=120) as r, open(tmp, "wb") as f:
                shutil.copyfileobj(r, f)
            os.makedirs(dest, exist_ok=True)
            if info["kind"] == "zip":
                with zipfile.ZipFile(tmp) as z:
                    z.extractall(dest)
            else:
                _extract_7z(tmp, dest, log, key)
            if os.path.isfile(os.path.join(dest, info["check"])):
                log("  %-12s installed to %s" % (key, dest))
            else:
                failures.append(key)
                log("  %-12s unpacked but %s not found" % (key, info["check"]))
        except Exception as e:  # noqa
            failures.append(key)
            log("  %-12s FAILED: %s" % (key, e))
        finally:
            try:
                os.unlink(tmp)
            except Exception:  # noqa
                pass
    _cache.clear()
    return failures
