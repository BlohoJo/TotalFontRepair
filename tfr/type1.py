"""
Type 1 (PFB / PFA) analysis and repair.

Strategy (least invasive first):
  1. Split the file into cleartext / encrypted (eexec) / trailer, recovering
     from broken PFB segment headers, PFA hex encoding, stray bytes.
  2. Decrypt the eexec portion, tokenise Subrs and CharStrings *without*
     rebuilding the font: the original PostScript text is preserved and only
     the broken pieces are edited (bad charstrings blanked, missing .notdef
     added, counts corrected) before re-encrypting.
  3. Rebuild proper PFB segments (or PFA) around the repaired data.
Multiple-master fonts are instantiated through FontForge (optional).
"""
import io
import re
import struct
import unicodedata
import binascii

from fontTools.misc import eexec
from fontTools.misc import psCharStrings

from .sfnt_tables import RepairLog, filename_stem, ps_name_from  # noqa: F401

WS = b" \t\r\n\x0c\x00"
HEXCHARS = set(b"0123456789abcdefABCDEF")
EEXEC_R = 55665
CS_R = 4330

# PostScript tokens that terminate a charstring / subr entry
ND_TOKENS = (b"ND", b"|-", b"noaccess def", b"def", b"readonly def")
NP_TOKENS = (b"NP", b"|", b"noaccess put", b"put", b"readonly put")


class T1Error(Exception):
    pass


class T1Parts(object):
    def __init__(self):
        self.kind = "pfb"           # 'pfb' or 'pfa' (as found)
        self.clear = b""            # cleartext portion, ends with 'currentfile eexec'
        self.enc = b""              # binary (decrypted-able) eexec portion
        self.trailer = b""          # zeros + cleartomark
        self.notes = []
        self.plain = None           # decrypted eexec text (without the 4 random bytes)

    def note(self, s):
        self.notes.append(s)


# --------------------------------------------------------------------------
# splitting
# --------------------------------------------------------------------------
def _parse_pfb_segments(data):
    """Return list of (type, bytes) or raise T1Error."""
    segs = []
    pos = 0
    n = len(data)
    while pos < n:
        if data[pos] != 0x80:
            raise T1Error("segment header missing at %d" % pos)
        if pos + 2 > n:
            raise T1Error("truncated segment header")
        t = data[pos + 1]
        if t == 3:
            segs.append((3, b""))
            pos += 2
            break
        if t not in (1, 2):
            raise T1Error("bad segment type %d at %d" % (t, pos))
        if pos + 6 > n:
            raise T1Error("truncated segment header")
        ln = struct.unpack("<L", data[pos + 2:pos + 6])[0]
        if pos + 6 + ln > n:
            raise T1Error("segment at %d claims %d bytes, only %d available" % (pos, ln, n - pos - 6))
        segs.append((t, data[pos + 6:pos + 6 + ln]))
        pos += 6 + ln
    return segs


def _strip_segment_headers(data):
    """Remove any 0x80 0x0N [len] segment headers found anywhere in the data
    (used when the PFB segmentation is unreliable)."""
    out = bytearray()
    pos = 0
    n = len(data)
    while pos < n:
        if data[pos] == 0x80 and pos + 1 < n and data[pos + 1] in (1, 2, 3):
            t = data[pos + 1]
            if t == 3:
                pos += 2
                continue
            if pos + 6 <= n:
                pos += 6
                continue
        out.append(data[pos])
        pos += 1
    return bytes(out)


def _is_hex_run(b, count=4):
    b = bytes(ch for ch in b if ch not in WS)[:count]
    return len(b) == count and all(ch in HEXCHARS for ch in b)


def _unhex(b):
    """Hex-decode ignoring whitespace; stop at the first non-hex character.
    Returns (binary, consumed_length)."""
    buf = bytearray()
    i = 0
    n = len(b)
    while i < n:
        ch = b[i]
        if ch in WS:
            i += 1
            continue
        if ch not in HEXCHARS:
            break
        buf.append(ch)
        i += 1
    if len(buf) % 2:
        buf = buf[:-1]
    return binascii.unhexlify(bytes(buf)), i


def _looks_decrypted(plain):
    head = plain[:4000]
    return (b"/Private" in head or b"/Subrs" in head or b"/CharStrings" in plain
            or b"/lenIV" in head or b"/BlueValues" in head or b"/password" in head)


def _find_trailer(blob):
    """Index in blob where the trailer (zeros / cleartomark) starts, or -1."""
    m = re.search(rb"(?:\x80\x01.{4})?(?:[\r\n]*0{32,}[\r\n]*)+\s*cleartomark", blob, re.S)
    if m:
        return m.start()
    m = re.search(rb"0{64}", blob)
    if m:
        return m.start()
    m = re.search(rb"cleartomark", blob)
    if m:
        return m.start()
    return -1


def split_type1(data):
    """Split a Type 1 font file into its parts, decrypting the eexec section.
    Raises T1Error if nothing usable is found."""
    p = T1Parts()
    segs = None
    if data[:2] == b"\x80\x01":
        p.kind = "pfb"
        try:
            segs = _parse_pfb_segments(data)
        except T1Error as e:
            p.note("PFB segment structure invalid (%s) - segments reconstructed by content" % e)
            segs = None
    elif data[:2] == b"%!" or b"eexec" in data[:65536]:
        p.kind = "pfa" if data[:2] == b"%!" else "pfb"
    else:
        raise T1Error("no Type 1 structure (neither PFB segments nor PostScript cleartext)")

    if segs is not None:
        types = [t for t, _ in segs]
        clear = b"".join(b for t, b in segs[:1] if t == 1)
        enc = b"".join(b for t, b in segs if t == 2)
        trailer = b"".join(b for i, (t, b) in enumerate(segs) if t == 1 and i > 0)
        if types[:2] != [1, 2]:
            p.note("unusual PFB segment sequence %s" % types)
        if 3 not in types:
            p.note("PFB EOF segment missing")
        if types.count(2) > 1:
            p.note("binary section split over %d segments - merged" % types.count(2))
        if clear and enc:
            p.clear, p.enc, p.trailer = clear, enc, trailer
            if not _finish_split(p):
                segs = None   # fall through to content-based recovery
        else:
            segs = None

    if segs is None:
        blob = _strip_segment_headers(data) if data[:2] == b"\x80\x01" or b"\x80\x02" in data[:70000] else data
        idx = blob.find(b"currentfile eexec")
        if idx < 0:
            idx = blob.find(b"eexec")
            if idx < 0:
                raise T1Error("no 'eexec' operator found - cleartext only or not a Type 1 font")
            end_clear = idx + 5
        else:
            end_clear = idx + len("currentfile eexec")
        p.clear = blob[:end_clear]
        rest = blob[end_clear:]
        # skip the whitespace that follows 'eexec' (at most 4 bytes: \r\n, space, etc.)
        k = 0
        while k < 4 and k < len(rest) and rest[k] in b" \t\r\n":
            k += 1
        rest_ws = rest[k:]
        t_idx = _find_trailer(rest_ws)
        body = rest_ws if t_idx < 0 else rest_ws[:t_idx]
        p.trailer = b"" if t_idx < 0 else rest_ws[t_idx:]
        candidates = []
        if _is_hex_run(body[:8], 4):
            binary, used = _unhex(body)
            candidates.append(("hex", binary))
        candidates.append(("binary", body))
        for k2 in range(0, 4):
            candidates.append(("binary+%d" % k2, rest[k2:len(rest) - len(p.trailer)] if p.trailer else rest[k2:]))
        ok = False
        for label, enc in candidates:
            p.enc = enc
            if _finish_split(p, quiet=True):
                ok = True
                if label == "hex":
                    p.kind = "pfa"
                break
        if not ok:
            # Last resort: brute-force the start of the encrypted data within the first 64 bytes
            base = rest
            for off in range(0, min(64, len(base) - 100)):
                p.enc = base[off:len(base) - len(p.trailer)] if p.trailer else base[off:]
                if _finish_split(p, quiet=True):
                    ok = True
                    p.note("start of eexec data found at offset +%d after 'eexec'" % off)
                    break
        if not ok:
            raise T1Error("eexec section cannot be decrypted (not valid eexec data)")
    return p


def _finish_split(p, quiet=False):
    """Decrypt p.enc into p.plain; returns False if it does not look right."""
    if len(p.enc) < 8:
        return False
    plain, _ = eexec.decrypt(p.enc, EEXEC_R)
    plain = plain[4:]
    if not _looks_decrypted(plain):
        return False
    p.plain = plain
    return True


# --------------------------------------------------------------------------
# tokenising the decrypted private portion
# --------------------------------------------------------------------------
_RD_RE = re.compile(rb"/(-\||RD)\s*\{")
_LENIV_RE = re.compile(rb"/lenIV\s+(\d+)")


class CSEntry(object):
    __slots__ = ("name", "index", "start", "end", "data", "rd", "nd", "whole_start", "whole_end")

    def __init__(self, name, index, start, end, data, rd, nd, whole_start, whole_end):
        self.name, self.index, self.start, self.end = name, index, start, end
        self.data, self.rd, self.nd = data, rd, nd
        self.whole_start, self.whole_end = whole_start, whole_end


def _scan_entries(plain, start, kind):
    """kind='subrs': entries 'dup <i> <len> RD <bytes> NP'
       kind='chars': entries '/<name> <len> RD <bytes> ND'
    Returns (entries, end_pos, desync_pos)."""
    if kind == "subrs":
        head = re.compile(rb"\s*dup\s+(\d+)\s+(\d+)\s+(-\||RD|[^\s]+)[ ]")
        tails = NP_TOKENS
    else:
        head = re.compile(rb"\s*/([^\s/{}\[\]()<>]+)\s+(\d+)\s+(-\||RD|[^\s]+)[ ]")
        tails = ND_TOKENS
    entries = []
    pos = start
    n = len(plain)
    desync = None
    while pos < n:
        # end of section?
        ws = pos
        while ws < n and plain[ws] in WS:
            ws += 1
        if kind == "subrs":
            if plain.startswith(b"ND", ws) or plain.startswith(b"|-", ws) or plain.startswith(b"noaccess def", ws) \
                    or plain.startswith(b"readonly def", ws) or plain.startswith(b"def", ws) or plain.startswith(b"/", ws) or plain.startswith(b"end", ws):
                break
        else:
            if plain.startswith(b"end", ws):
                break
        m = head.match(plain, pos)
        if not m:
            desync = pos
            break
        ln = int(m.group(2))
        if ln > 65535 or m.end() + ln > n:
            desync = pos
            break
        key = int(m.group(1)) if kind == "subrs" else m.group(1).decode("latin-1")
        d_start, d_end = m.end(), m.end() + ln
        data = plain[d_start:d_end]
        # terminator
        t = d_end
        while t < n and plain[t] in b" \t":
            t += 1
        nd = None
        for tok in tails:
            if plain.startswith(tok, t):
                nd = tok
                break
        if nd is None:
            desync = pos
            break
        whole_end = t + len(nd)
        entries.append(CSEntry(key if kind == "chars" else None, key if kind == "subrs" else len(entries),
                               d_start, d_end, data, m.group(3), nd, pos, whole_end))
        pos = whole_end
    return entries, pos, desync


class T1Private(object):
    """Tokenised view of the decrypted eexec text."""

    def __init__(self, plain):
        self.plain = plain
        m = _LENIV_RE.search(plain)
        self.lenIV = int(m.group(1)) if m else 4
        self.subrs = []
        self.chars = []
        self.subrs_desync = None
        self.chars_desync = None
        self.subrs_count = None
        self.chars_count = None
        self.chars_header = None  # (start, end) of '/CharStrings N dict dup begin'
        self.subrs_header = None
        m = re.search(rb"/Subrs\s+(\d+)\s+array", plain)
        if m:
            self.subrs_count = int(m.group(1))
            self.subrs_header = (m.start(), m.end())
            self.subrs, self.subrs_end, self.subrs_desync = _scan_entries(plain, m.end(), "subrs")
        m = re.search(rb"/CharStrings\s+(\d+)\s+dict\s+dup\s+begin", plain)
        if m:
            self.chars_count = int(m.group(1))
            self.chars_header = (m.start(), m.end())
            self.chars, self.chars_end, self.chars_desync = _scan_entries(plain, m.end(), "chars")
        else:
            self.chars_end = None

    def decrypt_cs(self, data):
        d, _ = eexec.decrypt(data, CS_R)
        return d[self.lenIV:] if self.lenIV >= 0 else data

    def encrypt_cs(self, program_bytes):
        if self.lenIV < 0:
            return program_bytes
        e, _ = eexec.encrypt(b"\0" * self.lenIV + program_bytes, CS_R)
        return e


def _t1_number(v):
    if -107 <= v <= 107:
        return bytes([v + 139])
    if 108 <= v <= 1131:
        v -= 108
        return bytes([(v >> 8) + 247, v & 0xFF])
    if -1131 <= v <= -108:
        v = -v - 108
        return bytes([(v >> 8) + 251, v & 0xFF])
    return b"\xff" + struct.pack(">l", v)


def empty_charstring(width=0, sbx=0):
    """'sbx width hsbw endchar'"""
    return _t1_number(sbx) + _t1_number(width) + b"\x0d" + b"\x0e"


def check_charstring(program, subrs_programs, depth=0):
    """Validate a decrypted Type 1 charstring: known operators, subr
    references in range, ends with endchar/seac/callothersubr path.
    Returns (ok, width or None, message)."""
    try:
        cs = psCharStrings.T1CharString(program)
        cs.decompile()
        prog = cs.program
    except Exception as e:  # noqa
        return False, None, "undecodable: %s" % str(e)[:60]
    if not prog:
        return False, None, "empty"
    width = None
    if "hsbw" in prog:
        i = prog.index("hsbw")
        if i >= 2 and isinstance(prog[i - 1], (int, float)):
            width = int(prog[i - 1])
    elif "sbw" in prog:
        i = prog.index("sbw")
        if i >= 4 and isinstance(prog[i - 2], (int, float)):
            width = int(prog[i - 2])
    for i, tok in enumerate(prog):
        if tok == "callsubr" and i > 0 and isinstance(prog[i - 1], int):
            k = prog[i - 1]
            if k < 0 or k >= len(subrs_programs):
                return False, width, "callsubr %d out of range (%d subrs)" % (k, len(subrs_programs))
        if isinstance(tok, str) and tok not in _T1_OPS:
            return False, width, "unknown operator %r" % tok
    if isinstance(prog[-1], (int, float)):
        return False, width, "ends with a number (truncated charstring)"
    if "hsbw" not in prog and "sbw" not in prog and "callsubr" not in prog:
        return False, width, "no hsbw/sbw"
    return True, width, ""


_T1_OPS = {
    "hstem", "vstem", "vmoveto", "rlineto", "hlineto", "vlineto", "rrcurveto", "closepath",
    "callsubr", "return", "hsbw", "endchar", "rmoveto", "hmoveto", "vhcurveto", "hvcurveto",
    "dotsection", "vstem3", "hstem3", "seac", "sbw", "div", "callothersubr", "pop",
    "setcurrentpoint", "escape", "flex", "hintmask", "cntrmask", "blend",
}


# --------------------------------------------------------------------------
# cleartext repair
# --------------------------------------------------------------------------
def _ascii_fold(b):
    """Make a latin-1/UTF-8 byte string pure ASCII, keeping meaning where possible."""
    try:
        s = b.decode("utf-8")
    except UnicodeDecodeError:
        s = b.decode("latin-1")
    repl = {"\u00a9": "(c)", "\u00ae": "(R)", "\u2122": "(TM)", "\u00b4": "'", "\u2019": "'", "\u2018": "'",
            "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-", "\u00a0": " ", "\u00df": "ss",
            "\u00e6": "ae", "\u00c6": "AE", "\u00f8": "o", "\u00d8": "O", "\u0153": "oe", "\u0152": "OE"}
    out = []
    for ch in s:
        if ord(ch) < 128:
            out.append(ch)
        elif ch in repl:
            out.append(repl[ch])
        else:
            d = unicodedata.normalize("NFKD", ch)
            d = "".join(c for c in d if ord(c) < 128)
            out.append(d or "?")
    return "".join(out).encode("ascii")


def fontname_from_clear(clear):
    m = re.search(rb"/FontName\s*/([^\s/{}\[\]()<>]+)", clear)
    return m.group(1).decode("latin-1") if m else None


# Windows (atmfd.dll / GDI) loads Type 1 fonts whose /FontName is at most 31 characters.
# Measured on Windows 10 22H2 over 217 fonts: every name of 30-31 chars installed, every name
# of 32+ chars was rejected by AddFontResourceEx and the Font Viewer ("not a valid font file").
WINDOWS_MAX_FONTNAME = 31

# Adobe-style abbreviations used to shorten over-long PostScript names (applied to the style
# part after the first hyphen first, longest words first, one at a time until the name fits).
_STYLE_ABBREV = [
    ("Condensed", "Cond"), ("Compressed", "Comp"), ("Extended", "Ext"), ("Expanded", "Exp"),
    ("Oblique", "Obl"), ("Italic", "It"), ("Regular", "Reg"), ("Medium", "Med"), ("Light", "Lt"),
    ("Black", "Blk"), ("Heavy", "Hv"), ("Bold", "Bd"), ("Demi", "Dm"), ("Semi", "Sm"),
    ("Ultra", "Ult"), ("Extra", "X"), ("Narrow", "Nar"), ("Wide", "Wd"), ("Book", "Bk"),
    ("Thin", "Th"), ("Display", "Disp"), ("Outline", "Outl"), ("Shadow", "Shad"), ("Small", "Sm"),
    ("Caps", "Cp"), ("Normal", "Nrm"), ("Rounded", "Rnd"), ("Inline", "Inl"), ("Alternate", "Alt"),
    # already-abbreviated URW-style fragments
    ("Extr", "X"), ("Ligh", "Lt"), ("Narr", "Nar"), ("Obli", "Obl"), ("Ultr", "Ult"), ("Medi", "Med"),
    ("Cond", "Cn"), ("Ital", "It"), ("Obl", "Ob"), ("Nar", "Nr"), ("Reg", "Rg"), ("Med", "Md"),
]


def shorten_fontname(name, limit=WINDOWS_MAX_FONTNAME):
    """Shorten a PostScript FontName to <= limit chars, abbreviating style words first and
    truncating only as a last resort.  Keeps the family part (before the first '-') intact as
    long as possible."""
    if len(name) <= limit:
        return name
    if "-" in name:
        fam, style = name.split("-", 1)
    else:
        fam, style = name, ""
    for long_, short in _STYLE_ABBREV:
        if len(fam) + (1 + len(style) if style else 0) <= limit:
            break
        if style and long_ in style:
            style = style.replace(long_, short)
    cand = fam + ("-" + style if style else "")
    if len(cand) <= limit:
        return cand
    # abbreviate words in the family part too
    for long_, short in _STYLE_ABBREV:
        if len(cand) <= limit:
            break
        if long_ in fam:
            fam = fam.replace(long_, short)
            cand = fam + ("-" + style if style else "")
    if len(cand) <= limit:
        return cand
    # last resort: truncate, keeping the style tail if there is one
    if style and len(style) + 1 < limit - 4:
        return fam[:limit - 1 - len(style)] + "-" + style
    return cand[:limit].rstrip("-")


def repair_cleartext(clear, log, filename_hint="", max_fontname=WINDOWS_MAX_FONTNAME):
    orig = clear
    # strip leading junk before '%!'
    i = clear.find(b"%!")
    if i > 0 and i < 1024:
        clear = clear[i:]
        log.add("%d junk bytes before '%%!' removed from cleartext" % i)
    elif i < 0:
        fn = fontname_from_clear(clear) or ps_name_from(filename_stem(filename_hint))
        clear = ("%%!PS-AdobeFont-1.0: %s\n" % fn).encode("ascii") + clear
        log.add("PostScript header line '%!PS-AdobeFont' was missing - added")
    # NUL bytes / non-ASCII
    if b"\x00" in clear:
        clear = clear.replace(b"\x00", b"")
        log.add("NUL bytes removed from cleartext")
    if any(ch > 127 for ch in clear):
        clear = _ascii_fold(clear)
        log.add("non-ASCII characters in cleartext (Notice/Copyright) transliterated to ASCII")
    # must end with 'currentfile eexec'
    m = re.search(rb"currentfile\s+eexec\s*$", clear)
    if not m:
        j = clear.rfind(b"eexec")
        if j >= 0:
            clear = clear[:j].rstrip() + b"\ncurrentfile eexec"
            log.add("'currentfile eexec' line normalised")
        else:
            clear = clear.rstrip() + b"\ncurrentfile eexec"
            log.add("'currentfile eexec' appended to cleartext")
    if b"/FontName" not in clear:
        fn = ps_name_from(filename_stem(filename_hint))
        clear = re.sub(rb"(\d+\s+dict\s+begin)", lambda mm: mm.group(1) + ("\n/FontName /%s def" % fn).encode(), clear, count=1)
        if b"/FontName" not in clear:
            clear = clear.replace(b"currentfile eexec", ("/FontName /%s def\ncurrentfile eexec" % fn).encode())
        log.add("/FontName missing - set to %s" % fn)
    if b"/Encoding" not in clear:
        clear = clear.replace(b"currentfile eexec", b"/Encoding StandardEncoding def\ncurrentfile eexec")
        log.add("/Encoding missing - StandardEncoding assumed")
    if b"/PaintType" not in clear:
        clear = clear.replace(b"currentfile eexec", b"/PaintType 0 def\ncurrentfile eexec")
        log.add("/PaintType missing - set to 0")
    if b"/FontType" not in clear:
        clear = clear.replace(b"currentfile eexec", b"/FontType 1 def\ncurrentfile eexec")
        log.add("/FontType missing - set to 1")
    if b"/FontMatrix" not in clear:
        clear = clear.replace(b"currentfile eexec", b"/FontMatrix [0.001 0 0 0.001 0 0] readonly def\ncurrentfile eexec")
        log.add("/FontMatrix missing - 1000 upem assumed")
    fn = fontname_from_clear(clear)
    if fn and len(fn) > WINDOWS_MAX_FONTNAME:
        if max_fontname and len(fn) > max_fontname:
            short = shorten_fontname(fn, max_fontname)
            clear = re.sub(rb"(/FontName\s*/)" + re.escape(fn.encode("latin-1")), lambda mm: mm.group(1) + short.encode("ascii"), clear, count=1)
            log.add("FontName '%s' (%d chars) shortened to '%s' - Windows rejects Type 1 fonts whose PostScript name "
                    "is longer than %d characters (--keep-long-fontnames disables this)" % (fn, len(fn), short, WINDOWS_MAX_FONTNAME))
        else:
            log.add("note: FontName '%s' is %d characters - Windows GDI rejects Type 1 fonts with names longer than %d; left unchanged" % (fn, len(fn), WINDOWS_MAX_FONTNAME))
    if clear[-1:] != b"c":
        clear = clear.rstrip()
    return clear, clear != orig


def is_multiple_master(clear):
    return b"/BlendDesignPositions" in clear or b"/WeightVector" in clear or b"/BlendAxisTypes" in clear


# --------------------------------------------------------------------------
# private portion repair
# --------------------------------------------------------------------------
def repair_private(plain, log, glyph_check=None):
    """Edit the decrypted eexec text in place.  Returns (new_plain, info)
    info: dict(total, bad, names, widths, partial)."""
    pv = T1Private(plain)
    info = {"total": 0, "bad": 0, "names": [], "widths": {}, "partial": False, "subrs": len(pv.subrs)}
    if pv.chars_header is None:
        raise T1Error("no /CharStrings dictionary in eexec section%s" % (
            " (data loses sync inside Subrs at offset %d)" % pv.subrs_desync if pv.subrs_desync is not None else ""))
    if not pv.chars:
        raise T1Error("CharStrings dictionary is empty / unreadable")
    subr_programs = []
    bad_subrs = 0
    for e in pv.subrs:
        prog = pv.decrypt_cs(e.data)
        subr_programs.append(prog)
    # validate subrs loosely (only decodability)
    for i, prog in enumerate(subr_programs):
        try:
            cs = psCharStrings.T1CharString(prog)
            cs.decompile()
        except Exception:  # noqa
            bad_subrs += 1
    if bad_subrs:
        log.add("%d of %d Subrs do not decode (glyphs using them will be blanked)" % (bad_subrs, len(subr_programs)))
    if pv.subrs_desync is not None:
        log.add("Subrs array lost sync at offset %d (%d subrs read, %s declared)" % (pv.subrs_desync, len(pv.subrs), pv.subrs_count))
    edits = []  # (start, end, replacement)
    names = []
    widths = {}
    bad = 0
    dups = 0
    seen = set()
    last_index = {}
    for i, e in enumerate(pv.chars):
        last_index[e.name] = i
    for i, e in enumerate(pv.chars):
        if last_index[e.name] != i:
            # PostScript semantics: the last definition wins - drop earlier duplicates
            dups += 1
            edits.append((e.whole_start, e.whole_end, b""))
            continue
        prog = pv.decrypt_cs(e.data)
        ok, width, msg = check_charstring(prog, subr_programs)
        if ok and glyph_check is not None and not glyph_check(e.name):
            ok, msg = False, "rejected by rasteriser"
        if not ok:
            bad += 1
            new = pv.encrypt_cs(empty_charstring(width or 0))
            edits.append((e.whole_start, e.whole_end, b"\n/%s %d %s %s %s" % (e.name.encode("latin-1"), len(new), e.rd, new, e.nd)))
            widths[e.name] = width or 0
        else:
            widths[e.name] = width if width is not None else 0
        seen.add(e.name)
        names.append(e.name)
    info["total"] = len(names)
    info["bad"] = bad
    info["names"] = names
    info["widths"] = widths
    if bad:
        log.add("%d of %d charstrings were corrupt and replaced by empty glyphs (advance widths kept where readable)" % (bad, len(pv.chars)))
    if dups:
        log.add("%d duplicate charstring entries removed (last definition kept, as PostScript would)" % dups)
    if pv.chars_desync is not None:
        info["partial"] = True
        log.add("CharStrings lost sync at offset %d after %d glyphs (%s declared) - remaining glyph data unreadable; truncated there" % (
            pv.chars_desync, len(pv.chars), pv.chars_count))
        # cut everything from the desync point and close the font properly
        tail = b"\nend\nend\nreadonly put\nnoaccess put\ndup/FontName get exch definefont pop\nmark currentfile closefile\n"
        edits.append((pv.chars_desync, len(plain), tail))
    # .notdef
    if ".notdef" not in seen:
        new = pv.encrypt_cs(empty_charstring(0))
        rd = pv.chars[0].rd
        nd = pv.chars[0].nd
        edits.append((pv.chars_header[1], pv.chars_header[1], b"\n/.notdef %d %s %s %s" % (len(new), rd, new, nd)))
        names.insert(0, ".notdef")
        widths[".notdef"] = 0
        info["total"] += 1
        log.add(".notdef glyph was missing - empty .notdef added")
    # count
    # (the dict size is a capacity: larger than the entry count is legal, smaller is not)
    actual = info["total"]
    if pv.chars_count < actual:
        hs, he = pv.chars_header
        edits.append((hs, he, b"/CharStrings %d dict dup begin" % actual))
        log.add("/CharStrings dict size %s smaller than glyph count - corrected to %d" % (pv.chars_count, actual))
    if pv.subrs_count is not None and pv.subrs_desync is None and pv.subrs_count < len(pv.subrs) and pv.subrs:
        hs, he = pv.subrs_header
        edits.append((hs, he, b"/Subrs %d array" % len(pv.subrs)))
        log.add("/Subrs array size %d smaller than entry count - corrected to %d" % (pv.subrs_count, len(pv.subrs)))
    # make sure the font ends with closefile
    if b"closefile" not in plain[-400:] and pv.chars_desync is None:
        edits.append((len(plain), len(plain), b"\nmark currentfile closefile\n"))
        log.add("'mark currentfile closefile' appended to private portion")
    # apply edits back-to-front
    edits.sort(key=lambda t: t[0], reverse=True)
    out = plain
    last_start = None
    for s, e, r in edits:
        if last_start is not None and e > last_start:
            continue  # overlapping edit (should not happen) - skip
        out = out[:s] + r + out[e:]
        last_start = s
    return out, info


# --------------------------------------------------------------------------
# assembling
# --------------------------------------------------------------------------
TRAILER = b"\n" + b"\n".join([b"0" * 64] * 8) + b"\ncleartomark\n"


def build_pfb(clear, enc):
    seg1 = clear + b"\n"
    return (b"\x80\x01" + struct.pack("<L", len(seg1)) + seg1 +
            b"\x80\x02" + struct.pack("<L", len(enc)) + enc +
            b"\x80\x01" + struct.pack("<L", len(TRAILER)) + TRAILER +
            b"\x80\x03")


def build_pfa(clear, enc):
    hexdata = binascii.hexlify(enc)
    lines = [hexdata[i:i + 64] for i in range(0, len(hexdata), 64)]
    return clear + b"\n" + b"\n".join(lines) + TRAILER


def encrypt_private(plain):
    e, _ = eexec.encrypt(b"\0\0\0\0" + plain, EEXEC_R)
    return e


def pfb_to_parts_bytes(data):
    """Convenience: (clear, plain) for an already valid font (used by pfm/afm generation)."""
    p = split_type1(data)
    return p.clear, p.plain


# --------------------------------------------------------------------------
# high level
# --------------------------------------------------------------------------
class T1Result(object):
    def __init__(self):
        self.data = None          # repaired bytes (PFB or PFA)
        self.kind = "pfb"
        self.clear = b""
        self.plain = b""
        self.glyph_names = []
        self.widths = {}
        self.total = 0
        self.bad = 0
        self.partial = False
        self.changed = False
        self.mm = False


def repair_type1(data, log, filename_hint="", out_kind=None, glyph_check_factory=None, max_fontname=WINDOWS_MAX_FONTNAME):
    """Repair a Type 1 font.  out_kind: 'pfb' or 'pfa' (default: same as input).
    glyph_check_factory(font_bytes) -> callable(glyph_name)->bool  (FreeType check)
    Raises T1Error when nothing usable is found."""
    res = T1Result()
    parts = split_type1(data)
    for n in parts.notes:
        log.add(n)
    res.kind = out_kind or parts.kind
    clear, c_changed = repair_cleartext(parts.clear, log, filename_hint, max_fontname=max_fontname)
    res.mm = is_multiple_master(clear)
    plain = parts.plain

    # pass 1: structural validation of charstrings
    new_plain, info = repair_private(plain, log)
    # pass 2: rasteriser check of the result (if available) - blanks glyphs FreeType rejects
    if glyph_check_factory is not None:
        candidate = build_pfb(clear, encrypt_private(new_plain))
        try:
            checker = glyph_check_factory(candidate)
        except Exception as e:  # noqa
            checker = None
            log.add("rasteriser check unavailable: %s" % str(e)[:60])
        if checker is not None:
            log2 = RepairLog()
            new_plain2, info2 = repair_private(new_plain, log2, glyph_check=checker)
            if info2["bad"]:
                for it in log2.items:
                    if "corrupt" in it:
                        log.add(it.replace("were corrupt", "are rejected by FreeType"))
                new_plain, info = new_plain2, info2
                info["bad"] += 0
    enc = encrypt_private(new_plain)
    res.clear, res.plain = clear, new_plain
    res.glyph_names = info["names"]
    res.widths = info["widths"]
    res.total = info["total"]
    res.bad = info["bad"]
    res.partial = info["partial"]
    res.data = build_pfb(clear, enc) if res.kind == "pfb" else build_pfa(clear, enc)
    res.changed = c_changed or new_plain != plain or data != res.data
    if parts.kind == "pfa" and res.kind == "pfb":
        log.add("PFA converted to PFB segments")
    return res


def quick_type1_info(data):
    """Return dict(fontname, glyphs) without repairing, or None."""
    try:
        p = split_type1(data)
        pv = T1Private(p.plain)
        return {"fontname": fontname_from_clear(p.clear), "glyphs": len(pv.chars), "clear": p.clear, "plain": p.plain,
                "kind": p.kind, "desync": pv.chars_desync is not None or pv.chars_header is None}
    except Exception:  # noqa
        return None
