# Total Font Repair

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

### Options

| Option | What it does |
|--------|--------------|
| `--jobs N` | Number of fonts repaired in parallel in folder mode (default: min(8, CPU cores)). |
| `-v`, `--verbose` | Show the full list of repair notes for **every** file on the console. Without it the console shows one line per file (status, format, glyph count, name) and prints the notes only for files that ended up `partial`, `failed`, `unrecoverable` or `skipped`. The notes are always written to `repair_log.txt` and `repair_report.csv` regardless of `-v`. |
| `--autohint` | Auto-hint TrueType fonts that have **no** hinting or **defective** hinting (see [Hinting](#hinting-and---autohint) below). Fonts whose existing hinting passes the checks are left alone. Needs ttfautohint. |
| `--autohint-missing` | Auto-hint **only** TrueType fonts that have no hinting at all. Existing hinting, good or bad, is never touched. |
| `--autohint-all` | Throw away the existing hinting of **every** TrueType font and replace it with ttfautohint output. |
| `--strip-hints` | Remove TrueType hinting from every font (no re-hinting unless an `--autohint` option is also given). |
| `--keep-long-fontnames` | Do not shorten Type 1 PostScript names longer than 31 characters (Windows will then refuse to install those fonts). |
| `--no-fontforge`, `--no-ots` | Skip FontForge / the OTS sanitizer as repair steps and verifiers. |
| `--install-tools` | Download portable Windows builds of t1utils and ttfautohint into `tools\` next to the script. |
| `--no-pip-install` | Do not `pip install` missing Python packages automatically. |
| `--proceed-without-tools` | Run even if FontForge is missing (reduced capability). |
| `--sort-s` | After repair, sort the output into sub-folders by **status**: `repaired\`, `ok\`, `partial\`, `failed\`, `unrecoverable\`, `skipped\`. |
| `--sort-st` | Two-tier sort: **status first, then font type** (e.g. `repaired\TrueType\`, `partial\Type_1\`, `skipped\Type_1\`). |
| `--sort-ts` | Two-tier sort: **font type first, then status** (e.g. `TrueType\repaired\`, `Type_1\skipped\`). |

The three `--sort-*` options are mutually exclusive. Type folders are `TrueType`, `OpenType`,
`TrueType_Collection`, `OpenType_Collection` (a `.ttc`/`.otc` is classified by looking at the
fonts inside it), `Type_1` (`.pfb`/`.pfa` and their `.afm`/`.pfm`) and `Raster` (`.fon`/`.fnt`).
Files that cannot be classified land in `Unknown` (no recognisable font structure or extension,
e.g. zero-byte files), `Web_Font` (`.woff`/`.woff2`/`.eot`) or `Mac_dfont`; these only occur
under `unrecoverable`/`skipped`. **Folders that would be empty are never created.**

Without a `--sort-*` option the output layout is unchanged: repaired/ok/partial fonts mirror the
source folder structure under the destination, failed fonts go to `Failed-verification\`,
unrecoverable to `Unrecoverable\`, skipped to `Skipped\`. Sorting runs after the repair and
after the reports are written, so `repair_report.csv` and `repair_log.txt` always stay in the
destination root and the source sub-folder structure is flattened into the sort folders (a file
name that occurs in two source sub-folders gets a ` (2)` suffix).

## Hinting and `--autohint`

**Hinting** is the set of tiny programs inside a TrueType font that nudge outlines onto the pixel
grid at small sizes so text stays crisp. Only TrueType-outline fonts (`.ttf`, TrueType-flavoured
`.ttc`) carry this kind of hinting; `.otf` (CFF) and Type 1 fonts use a different, declarative
kind that ttfautohint cannot produce, so the `--autohint` options never touch them, nor variable
fonts or collections (ttfautohint does not support those).

Without any `--autohint` option the tool **keeps whatever hinting the font has**, and only removes
it when the hint programs are so damaged that FreeType cannot execute them (that font is then
left unhinted and marked `gasp` smoothing-only, which renders fine on Windows 7+).

With an `--autohint` option, every repaired and verified TrueType font is first **assessed**:

| Class | Meaning | How it is detected |
|-------|---------|--------------------|
| `none` | no hinting | no glyph contains instructions |
| `ttfautohint` | already auto-hinted by ttfautohint | `TTFA` table or ttfautohint version string present |
| `bad` | hinting exists but is demonstrably defective | less than 25 % of the outline glyphs are hinted, **or** a render test (sample of ~100 glyphs at 9, 11, 13, 16 and 20 ppem, hinted vs. unhinted with FreeType's TrueType interpreter) shows more than 5 % of the renders with a glyph that vanishes, explodes, collapses, drifts by several pixels or whose advance width is thrown off |
| `good` | hinting exists and no defect was found | everything else |
| `n/a` | cannot be auto-hinted | CFF outlines, variable font, collection |

Then:

| | `none` | `bad` | `good` | `ttfautohint` | `n/a` |
|---|---|---|---|---|---|
| `--autohint-missing` | hint | keep | keep | keep | keep |
| `--autohint` | hint | **re-hint** | keep | keep | keep |
| `--autohint-all` | hint | re-hint | **re-hint** | re-hint | keep |

The ttfautohint result must pass the same verification suite as any other repair, and is assessed
again itself; if either fails, the previous (unhinted or originally hinted) font is kept and the
reason is logged. The assessment and the action taken are written to the new `hinting` column of
`repair_report.csv`, e.g. `bad (only 15 of 94 outline glyphs are hinted (16%)) -> auto-hinted
(defective hinting)`.

**Be honest about what "good" means here.** The check can prove hinting is *broken*; it cannot
prove it is *well made*. A font classed `good` has complete hinting that does not visibly damage
glyphs at text sizes - that is all. Carefully hand-hinted fonts (system fonts, professional
foundry releases) are in that class and are the reason the default `--autohint` leaves it alone;
if you know a particular font's hinting is poor but not broken, use `--autohint-all` on it.

ttfautohint is run with `--windows-compatibility` (so the hinted font also behaves under
GDI/ClearType), `--ttfa-table` (so a later run recognises the font as already auto-hinted),
hinting range 8-50 ppem, and falls back to `--symbol` for dingbat/symbol fonts that have no
Latin, Cyrillic or Greek letters (or no Unicode cmap at all) to derive blue zones from. If the
font's `OS/2 fsType` "restricted license embedding" bit is set, ttfautohint refuses to touch it
by default; the tool then re-runs it with `--ignore-restrictions`, because the repair has already
rewritten the font anyway - the bit itself is left as it was and the log says so. ttfautohint
writes a `ttfautohint (vX.Y.Z)` note into the font's version string, as it always does.
ttfautohint also rewrites the `name` table and drops the `(3,0)` Windows-Symbol name records of
symbol fonts; Windows GDI refuses a font whose only cmap is `(3,0)` without them, so the tool puts
those records back after hinting. When ttfautohint still fails (e.g. "broken table" on a font
with lost glyph data), the unhinted font is kept and the `hinting` column says
`NOT hinted (ttfautohint failed)`.

## What it does

1. **Dependency check** - pip packages (auto-install) and external tools (PATH + common folders).
2. **Sanity pre-check** - all-zero files, single repeated byte, tiny files, foreign file types
   (CAB, ZIP, PDF, PNG...), high-entropy data with no font structure -> copied unchanged to
   `Unrecoverable\`.
3. **Repair with escalation** until all verifiers pass:
   * sfnt: table directory recovery (scan for tables when the directory is garbage), checksum and
     alignment fix, head/maxp/hhea/hmtx/OS/2/name/cmap/post/kern repair, loca rebuilt from a glyf
     scan with resync after damaged regions (also when loca is all zeros / covers only a fraction of
     glyf; zero-filled regions are counted as lost glyphs, not as hundreds of empty ones), per-glyph validation (bad glyphs blanked, not the
     whole font dropped), cmap rebuilt from post/AGL names, layout tables pruned of bad glyph IDs,
     hinting kept unless FreeType cannot load it hinted (optionally re-hinted with ttfautohint, see above), CFF check; then fontTools full recompile,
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
   verifier go to `Failed-verification\`, unrecoverable originals to `Unrecoverable\`, and
   `skipped` files (web/Mac-only formats, and `.afm`/`.pfm` metrics files that have no `.pfb`/`.pfa`
   of the same name beside them) are copied unchanged to `Skipped\`. Files whose extension is not
   a font extension (`.zip`, `.txt`, `.exe`...) are ignored entirely; files with **no** extension are
   examined by content and end up in `Unrecoverable\` when they are not fonts.

See `TEST_RESULTS.md` for the test run over the 2,498-file corpus and which checks ran on
Linux versus only on Windows.
