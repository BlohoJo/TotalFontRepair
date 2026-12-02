# total_font_repair

Exhaustive repair tool for Windows-installable fonts: TrueType (.ttf), OpenType/CFF (.otf),
collections (.ttc/.otc), Type 1 (.pfb/.pfa with .afm/.pfm companions) and Windows bitmap/vector
.fon/.fnt. Format is detected from file content, not the extension. Python 3.9+ (run under
3.9.25 and 3.11 on Linux), Windows 10/11 and Linux.

## Install (Windows 10, PowerShell)

1. Python 3.9+ from https://www.python.org/downloads/windows/ (tick "Add python.exe to PATH").
2. Python packages (the script also tries `pip install` automatically when something is missing):

       python -m pip install -r requirements.txt

   * fontTools  https://pypi.org/project/fonttools/
   * freetype-py https://pypi.org/project/freetype-py/ (ships the FreeType DLL)
   * brotli https://pypi.org/project/Brotli/ (only needed to recognise WOFF2 - informational)
   * opentype-sanitizer https://pypi.org/project/opentype-sanitizer/ (ships the OTS binary)
   * optional: `pip install afdko` for the `tx` CFF tool.
3. External tools (searched on PATH and in the usual install folders):

   | Tool | Required | Download | Default folder searched |
   |------|----------|----------|-------------------------|
   | FontForge | **yes** (use `--proceed-without-tools` to run without it) | https://fontforge.org/en-US/downloads/windows/ | `C:\Program Files (x86)\FontForgeBuilds\bin`, `C:\Program Files\FontForgeBuilds\bin` |
   | t1utils (t1disasm/t1asm/t1binary) | no | **`python total_font_repair.py --install-tools`** or https://sourceforge.net/projects/gnuwin32/files/t1utils/1.34/t1utils-1.34-bin.zip/download (page: https://gnuwin32.sourceforge.net/packages/t1utils.htm; newer: MSYS2 `pacman -S mingw-w64-x86_64-t1utils`) | `tools\t1utils\bin` next to the script, `C:\Program Files\t1utils`, `C:\Program Files (x86)\GnuWin32\bin`, `C:\msys64\mingw64\bin` |
   | ttfautohint | no (`--autohint`) | **`--install-tools`** or https://sourceforge.net/projects/freetype/files/ttfautohint/1.8.4/ttfautohint-1.8.4-win32.7z/download (page: https://freetype.org/ttfautohint/#download) | `tools\ttfautohint` next to the script, `C:\Program Files\ttfautohint` |
   | afdko `tx` | no | `pip install afdko` | Python Scripts folder |
   | ots-sanitize | no | comes with `opentype-sanitizer` (`site-packages\ots\ots-sanitize.exe`) - found automatically | - |

   `python total_font_repair.py --install-tools` downloads the portable Windows builds of t1utils
   and ttfautohint into a `tools\` folder beside the script (needs `py7zr` from requirements.txt,
   or 7-Zip, to unpack the ttfautohint archive). It can be combined with a normal run:
   `python total_font_repair.py --install-tools broken_fonts`.

   If a required tool is missing the script prints the list with download links and exits.

## Usage

    python total_font_repair.py <source folder>
        Recursive. Output goes to .\Repaired (in the current directory), or Repaired(1), Repaired(2)...
        if that already exists. Relative sub-folder structure is preserved.

    python total_font_repair.py <source folder> <destination folder>
        Same, into the given folder; if it exists, (1), (2)... is appended.

    python total_font_repair.py <font file>
        Writes [REPAIRED]-<name> next to the source. For .pfb/.pfa the companion .afm/.pfm with
        the same base name are repaired too, or GENERATED from the font when missing
        -> [REPAIRED]-name.pfb / .afm / .pfm.

    python total_font_repair.py <font file> <destination font file>
        Same, with the given name. No format conversion is done: if the extension does not match
        the detected type you get e.g. "Source file is Type 1 - Repaired font files will be Type 1"
        and the correct extension is used.

Options: `--jobs N` (parallel workers, default min(8, CPUs)), `--no-fontforge`, `--no-ots`,
`--strip-hints`, `--autohint`, `--keep-long-fontnames`, `--install-tools`, `--no-pip-install`, `--proceed-without-tools`, `-v`.

## What it does

1. **Dependency check** - pip packages (auto-install) and external tools (PATH + common folders).
2. **Sanity pre-check** - all-zero files, single repeated byte, tiny files, foreign file types
   (CAB, ZIP, PDF, PNG...), high-entropy data with no font structure -> copied unchanged to
   `Unrecoverable\`.
3. **Repair with escalation** until all verifiers pass:
   * sfnt: table directory recovery (scan for tables when the directory is garbage), checksum and
     alignment fix, head/maxp/hhea/hmtx/OS/2/name/cmap/post/kern repair, loca rebuilt from a glyf
     scan with resync after damaged regions, per-glyph validation (bad glyphs blanked, not the
     whole font dropped), cmap rebuilt from post/AGL names, layout tables pruned of bad glyph IDs,
     hinting kept unless FreeType cannot load it hinted, CFF check; then fontTools full recompile,
     OTS-sanitised output, FontForge regenerate (same format), and finally a glyph-by-glyph rebuild
     (FontBuilder). TTC/OTC are split, repaired per sub-font and re-joined (shared tables kept).
   * Type 1: PFB segment header repair / PFA->PFB segment rebuild, eexec re-sync and re-encryption,
     cleartext fix (FontName, Encoding, non-ASCII), **PostScript FontName shortened to 31
     characters when longer** (Windows refuses to install Type 1 fonts with longer names - measured
     on Windows 10; style words are abbreviated Adobe-style, FullName/FamilyName are untouched,
     the PFM/AFM get the same name; `--keep-long-fontnames` disables this), Subrs/CharStrings re-sync, per-charstring check
     (structural + FreeType), duplicates removed, .notdef added; MM fonts kept and flagged.
     Companion .pfm/.afm repaired (char range, extents, dfMaxWidth, kern count, etmPointSize, ...)
     or generated; kerning merged from AFM KPX and PFM pairs.
   * .fon/.fnt: MZ/NE header and resource table parse (scan fallback), each FNT validated,
     damaged glyph cells blanked, container rebuilt with regenerated FONTDIR.
4. **Metrics/metadata retained** - only invalid values are changed; every change is logged.
5. **Verification** - fontTools full decompile + save, Windows structural rules (OS/2, name 3,x,
   cmap 3,1/3,0/3,10, head/hhea/maxp/post consistency), FreeType load of every glyph, OTS, FontForge
   open, t1disasm (Type 1, when t1utils is installed); **on Windows additionally**
   `gdi32.AddFontResourceExW(FR_PRIVATE)` (with `AddFontResourceW` as a second opinion) and a GDI+
   `PrivateFontCollection` test via ctypes. Type 1 fonts are given to GDI the way Windows itself
   loads them - as the pair `font.pfm|font.pfb` - so the PFM is part of the test; if GDI rejects
   the pair the tool tries, in order, a PFM regenerated from the font, a PFM written by FontForge,
   and a FontForge-regenerated PFB with each of those PFMs.
6. **Reports** - `repair_report.csv` and `repair_log.txt` in the destination folder with per-file
   status (`repaired` / `ok` / `partial N of M glyphs` / `failed` / `unrecoverable` / `skipped`),
   methods tried, verification results and every change made. Files that are already valid are
   rewritten with a normalised table directory and reported as `ok`. Outputs that still fail a
   verifier go to `Failed-verification\`, unrecoverable originals to `Unrecoverable\`.

See `TEST_RESULTS.md` for the test run over the 2,498-file corpus and which checks ran on
Linux versus only on Windows.
