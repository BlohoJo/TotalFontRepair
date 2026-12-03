# Test results - total_font_repair over `invalid_fonts.7z`

Run on Linux (Ubuntu, Python 3.11.17 - the code is written for and syntax-checked against
Python 3.9), fontTools 4.68, freetype-py, opentype-sanitizer (OTS), FontForge 20230101,
t1utils, ttfautohint. 8 worker processes.

    python total_font_repair.py src out_run1      ->  2326 font files processed in 103 s
    (2498 files in the archive; the 111 .pfm + 61 .afm companions are processed together
     with their .pfb and are not counted separately)





## 2026-12-02 (later): --autohint implemented, glyf scanner fixes

* **`--autohint` did nothing before this change.** The flag was parsed and stored but never read
  by the pipeline - no font was ever auto-hinted by v1-v3. It now exists in three forms
  (`--autohint-missing`, `--autohint`, `--autohint-all`) driven by a hinting assessment
  (`tfr/hinting.py`, see README "Hinting and --autohint"). Linux test on a 7-font sample
  (no-hint / sparse-hint / exploding-hint / three good / one CFF): each mode hinted exactly the
  classes the README table says; CFF skipped; the ttfautohint output re-assessed as `ttfautohint`
  and a second pass with `--autohint` kept all of them. Assessment over 400 of the Windows-repaired
  fonts: 280 good, 109 none, 8 bad, 3 n/a, 12 s total. **Not run on Windows** - the Windows
  ttfautohint build takes the same options, but please confirm with a run.
* **Degenerate loca.** `(BAD)Ashby Black (COPY 2).ttf` has a 41 KB glyf table but an all-zero
  loca; v3 accepted the zero loca as "valid" and shipped a font with 249 empty glyphs labelled
  `repaired 249/249`. The loca/glyf consistency step now rebuilds loca from a glyf scan whenever
  the loca covers less than half of a substantial glyf and the scan finds clearly more glyphs.
  Result: 188 of 249 glyphs recovered (the full printable ASCII range), `partial 188/249`.
* **Glyf scanner.** Two fixes found while doing that: (1) after a glyph that ends on an odd byte
  the scanner tried the odd offset first, where random bytes often parse as "0 contours +
  12288 instruction bytes" and swallow kilobytes - aligned offsets are now tried first and a
  candidate must be followed by another sane record; (2) zero-filled regions were walked as
  hundreds of 12-byte empty glyphs - they are now skipped as one gap and counted as lost glyph
  data. Glyphs padded in because the scan could not find them now count as *lost* (status
  `partial`), where v3 counted them as kept.
* **Regression over the full 2,326-font corpus (Linux, Python 3.9):** 2263 repaired, 20 ok,
  40 partial, 0 failed, 3 unrecoverable. Compared with Windows run #3 file by file, 33 files
  changed status or glyph counts. For every one of them the number of glyphs with actual outlines
  in the output is **equal or higher** than before (e.g. AvantGarde-Demi 38 -> 218, Ashby Black
  0 -> 188, Paisley Two 190 -> 243, Copperplate 201 -> 228, BACKS 101 -> 144, R 27 -> 70); the
  rest of the differences are the honest accounting (`partial` with the real loss instead of
  `repaired N/N` for fonts whose glyphs were already empty in v3).

## Windows 10 run #3 (user-supplied `Repaired` folder, 2026-12-02) - verified clean

Result on Windows 10 22H2 / Python 3.11.9 x64 / FontForge 2025.10.9: **2275 repaired, 17 ok,
31 partial, 0 failed, 3 unrecoverable** (the two all-zero .ttf and the CAB archive). Checked from
the report rather than the totals:

* All 217 Type 1 fonts: `WinGDI:ok` on the pfm|pfb pair, plus FreeType / fontTools-t1Lib /
  FontForge / t1disasm ok. The 15 fonts whose names were shortened all pass GDI now.
* All 2094 TTF + 11 OTF: fontTools, WinRules, FreeType, OTS, FontForge, WinGDI and WinGDI+ all ran;
  the only non-ok check is `WinRules` on `(BAD)eRCos) aosl.ttf` (2 usable glyphs, empty cmap -
  correctly `partial`). The .fon: FreeType cannot read it but GDI installs it (`partial`,
  1 of 6 bitmap sizes survived).
* `ots-sanitize` is now detected (`...\site-packages\ots\ots-sanitize.exe`).
* The two ITC Avant Garde MM fonts were rejected by GDI as-is and accepted after a FontForge
  regenerate - the escalation chain worked as designed on real Windows.

One reporting bug found: the two URW "Extra Wide" fonts (eexec loses sync in Subrs) were salvaged
by FontForge with **1 glyph** and reported as `repaired 1/1`. Fixed: when a FontForge/t1utils
regenerate returns far fewer glyphs than the original font's /Encoding, /CharStrings count or its
AFM/PFM imply, the result is `partial` with `1/224 glyphs` and an explanatory note. Linux re-run of
all 217 Type 1 fonts: 215 repaired, 2 partial (those two), 0 failed.

## Windows 10 run #2 (user-supplied `Repaired` folder, 2026-12-02) and fixes

Result on Windows: 2260 repaired, 17 ok, 31 partial, **15 failed**, 3 unrecoverable. The pfm|pfb
GDI test now works (202 of 217 Type 1 fonts pass `WinGDI`), the 15 failures all passed FreeType,
fontTools, FontForge and t1disasm and open in FontLab 8 / FontForge, but Windows Font Viewer says
"not a valid font file".

* **Root cause: PostScript /FontName length.** Cross-tabulating the Windows report:

  | /FontName length | fonts | WinGDI |
  |---|---|---|
  | <= 29 | 193 | all pass |
  | 30-31 | 9 | all pass |
  | 32-38 | 15 | **all fail** |

  Windows' Type 1 loader (atmfd.dll) accepts at most 31 characters. The log already noted the
  long names ("historically limited to 29; left unchanged") - the old 29 figure was wrong and
  leaving the name unchanged guaranteed the failure. Fixed: names longer than 31 are shortened
  (style words abbreviated Adobe-style, e.g. `BodoniAntiquaT-BoldCondensedItalic` ->
  `BodoniAntiquaT-BoldCondItalic`; truncation only as a last resort), FullName/FamilyName/Notice
  are untouched, and the PFM driver-info name and AFM FontName are written with the same
  shortened name so the three files agree. `--keep-long-fontnames` turns this off. Linux re-run:
  exactly those 15 fonts were shortened, 217/217 still pass every Linux check, all 217 pfb/pfm/afm
  triplets verified name-consistent. The real GDI acceptance still needs a Windows re-run.
* `ots-sanitize` still reported MISSING on Windows: the `ots` module's `OTS_SANITIZE` constant
  points at `site-packages\ots\ots-sanitize` **without** `.exe`; detection now also tries the
  `.exe` suffix. (The OTS check itself ran all along - `OTS:ok` appears for every sfnt font.)

## Windows 10 run (user-supplied logs, 2026-12-02) and fixes

The user ran v1 on Windows 10 Pro x64 22H2 (Python 3.11.9, FontForge 2025.10.9 x64, afdko `tx`):
2326 fonts, **215 failed, 5 unrecoverable**, the rest repaired/ok/partial exactly as on Linux.

* **All 215 failures were Type 1 (.pfb) with `WinGDI:FAIL` - a bug in the test, not in the fonts.**
  v1 passed a bare `.pfb` to `AddFontResourceExW`; Windows only loads Type 1 as the pair
  `"name.pfm|name.pfb"`, so GDI returned 0 for every one of them. Every TTF/OTF/FON that was
  given to GDI/GDI+ passed (`WinGDI:ok WinGDI+:ok` on 2108 files).
  Side effect of the bug: because the pre-companion verdict failed, v1 escalated every .pfb to
  `fontforge-regenerate` and adopted FontForge's rewrite on a score tie, which was unnecessary.
  Fixed: the GDI test now runs after the PFM is built, on a temp `font.pfm|font.pfb` pair, with
  escalation (regenerated PFM -> FontForge PFM -> FontForge PFB + PFM). Exercised on Linux with
  a fake GDI (reject-first-then-accept and always-reject scenarios) - the real call still needs
  a Windows re-run.
* **2 extra unrecoverable .pfb** (`(INV)URW Antiqua T Medium Extra Wide.pfb`,
  `(INV)URW Egyptienne T Medium Extra Wide Oblique.pfb`): on Linux FontForge 20230101 salvaged a
  1-glyph font from each (eexec loses sync inside Subrs); FontForge 2025.10.9 on Windows could
  not open them. Either way only 1 glyph of the font is recoverable - these are effectively
  unrecoverable on both platforms and the Linux "repaired 1/1" is the optimistic result.
* `ots-sanitize` was reported MISSING although the `ots` module (and its bundled exe) was used
  for every check - detection now looks inside `site-packages\ots\`.
* t1utils was detected but never called - now used as a `t1disasm` verifier and as a
  `t1disasm | t1asm` re-serialisation step before FontForge in the Type 1 escalation.
* `--install-tools` added (downloads portable t1utils 1.34 and ttfautohint 1.8.4 into `tools\`);
  download links in the missing-tools message corrected (the old lcdf.org zip link was wrong).
* Banner now prints bitness and OS (`Python 3.11.9 (64-bit) on Windows 10 AMD64`) instead of
  `sys.platform` (`win32` is the name of the Windows API family even on 64-bit).

Linux re-run of the 217 Type 1 fonts after the changes (Python 3.9.25): 217 repaired, 0 failed;
only 2 needed the t1utils/FontForge escalation (same two URW fonts as above).

## Totals

| status | count | meaning |
|---|---|---|
| repaired | 2272 | problems found and fixed; output passes every verifier |
| ok | 20 | no defects found; rewritten with normalised directory/checksums |
| partial | 31 | repaired, but some glyphs/resources could not be recovered |
| failed | 0 | output written but a verifier still rejects it |
| unrecoverable | 3 | no font structure at all - copied to `Unrecoverable\` |
| skipped | 0 | non-installable formats (none in the corpus) |

## By format

| format | files | repaired | ok | partial | unrecoverable |
|---|---|---|---|---|---|
| TrueType .ttf | 2097 | 2054 | 10 | 30 | 3 |
| OpenType .otf | 11 | 1 | 10 | 0 | 0 |
| Type 1 .pfb (+ .afm/.pfm) | 217 (+172 companions) | 217 | 0 | 0 | 0 |
| Windows .fon | 1 | 0 | 0 | 1 | 0 |

Every .pfb produced a repaired or generated `.pfm` **and** `.afm` (434 companion files written;
all parse with fontTools `afmLib` / the PFM structural validator). Two ITC Avant Garde Gothic MM
fonts are Multiple Master Type 1 - they load in FreeType and FontForge and are kept as MM with a
note (Windows GDI cannot use MM Type 1 directly). Two URW fonts whose eexec section had lost
sync got their CharStrings re-synchronised and all glyphs verified by FreeType.

### Unrecoverable (3)
* `(BAD)Arabic Transparent (COPY 2).ttf`, `(BAD)Ashby Bold (COPY 2).ttf` - entirely zero bytes.
* `(BAD)valkyro.ttf` - a Microsoft cabinet (MSCF) archive, not a font.

### Partial (31) - what was lost
* 29 TrueType fonts: 1-28 glyphs each (e.g. `(INV)LSCS Script Regular.ttf` 80/108,
  `(INV)Kathlita Regular.ttf` 199/222, `(INV)Haverford.ttf` 232/247) - glyf data overwritten /
  truncated; the loca table was rebuilt from a glyf scan that re-synchronises after the damaged
  region, damaged glyphs were replaced by empty glyphs with their original advance widths.
  `(BAD)eRCos) aosl.ttf` has only 3 glyphs of recoverable data and no usable cmap (2/3 kept, the
  WinRules check still flags the empty Microsoft cmap subtable - reported as partial, output written).
* `(INV)Celebration Text Fancy.fon`: the NE resource table lists 6 FONT resources but the file
  only contains the first one (9 pt, 225 characters, all kept) - rebuilt as a valid 1-face .fon.

## Corruption types found and how they were handled

| defect (approx. frequency) | handling |
|---|---|
| bad table checksums / wrong searchRange-entrySelector (almost all .ttf) | directory and checksums rebuilt |
| misaligned table offsets (hundreds) | tables re-laid out 4-byte aligned |
| head: wrong magic, version, flags bit 15, inverted bbox | fixed in place, bbox recomputed from glyphs |
| maxp numGlyphs garbage (e.g. 23026 for a 172-glyph font) | glyph count inferred from loca/hmtx/post consensus |
| loca/glyf out of sync, glyf truncated, tables overlapping | glyf scan with resync, loca rebuilt, per-glyph validation, bad glyphs blanked |
| missing OS/2 (16 fonts) | OS/2 v4 synthesised from hhea/hmtx/cmap/name (logged) |
| name table: empty / control-character / undecodable records, missing Windows (3,1) records | bad records dropped, missing required names synthesised from existing names or filename (logged) |
| cmap: junk sub-table offsets, wrong version, mappings to non-existent glyphs, no Microsoft sub-table | sub-tables salvaged individually; (3,1) rebuilt from (1,0)/post names + AGL |
| post format 2: garbage names, count mismatch, truncated strings | raw rewrite keeping valid names |
| hdmx / LTSH glyph-count mismatch, gvar truncated | records trimmed or table dropped (optional tables only) |
| kern with bad pair counts / unsorted pairs | pairs salvaged, table rebuilt, lost pairs logged |
| GSUB/GPOS/GDEF referencing missing glyphs | references pruned, table dropped only if it still fails to compile |
| hinting (fpgm/prep/cvt/glyph instructions) FreeType cannot execute (2 fonts) | hinting removed, logged (`--autohint` re-hints with ttfautohint) |
| DSIG (invalid after any change) | dropped |
| Type 1: wrong PFB segment lengths, eexec desync, duplicate CharStrings, missing .notdef, non-ASCII Notice, dict sizes | segments rebuilt, eexec re-synced and re-encrypted, duplicates removed (last kept), .notdef added |
| PFM: kern count past EOF (27), etmPointSize 0 (110), etmSize 0 (14), dfPoints 240, avg > max width, wrong charset / char range, wrong extents | fields recomputed from the font only where invalid; kern pairs kept and merged with AFM KPX |
| AFM: missing glyphs, wrong widths/bboxes, missing header fields | corrected from the font's charstrings; kerning preserved |
| .fon: NE resource table pointing outside the file | container rebuilt with the resources actually present, FONTDIR regenerated |

## What was verified where - honest assessment

Ran here on Linux for every output file:
* fontTools full decompile of every table + recompile/save round-trip;
* Windows structural rules emulation (required tables, OS/2 version/fields, name table
  platform-3 records, cmap (3,1)/(3,0)/(3,10) present and non-empty, head/hhea/maxp/post
  consistency, loca/glyf bounds, CFF parse);
* FreeType: every glyph loaded unhinted, a sample loaded hinted;
* OTS sanitizer (the same code used by browsers);
* FontForge open (for .ttf/.otf/.pfb/.fon);
* Type 1 additionally: fontTools `t1Lib` parse, PFB segment / eexec / charstring checks;
  PFM/AFM structural validators.

**Not run here** (code is present and only executes when `sys.platform == 'win32'`):
* `gdi32.AddFontResourceExW(FR_PRIVATE)` + `RemoveFontResourceExW` recognition test;
* GDI+ `PrivateFontCollection` (`GdipPrivateAddFontFile`) test;
* Windows Explorer preview / Font Viewer behaviour.

Passing fontTools + OTS + FreeType + FontForge is a strong predictor that GDI accepts a font,
but it is not identical to it - in particular Windows is stricter than FreeType about some
OS/2 and name-table details, and the .fon container was validated structurally and by FreeType/
FontForge only. Please run the tool on Windows (it will then report the GDI/GDI+ results in the
`verification` column of `repair_report.csv`) before relying on any specific file.

Also not verified: the CLI was exercised on Linux only (folder mode with the full corpus, single
file mode with a .pfb + companions and a mismatching `.ttf` destination name, which correctly
produced "Source file is Type 1 - Repaired font files will be Type 1"). Python 3.9
compatibility was confirmed by running the folder mode under CPython 3.9.25 (Linux) on a 4-font
sample (.ttf all-zeros -> Unrecoverable, .fon -> partial, .pfb+.pfm+.afm -> repaired, .otf -> ok),
matching the 3.11 results; it was not run under 3.9.18 on Windows.

## 2026-12-02 (Windows run #4 by the user, `--autohint`, 4,341 files incl. junk)

Status totals: repaired 2272, ok 12, partial 40, failed 0, unrecoverable 95 (87 zero-byte
extension-less files, 5 "Read Me" text files, 2 all-zero .ttf, 1 CAB archive), skipped 1922
(all orphan .afm/.pfm under `misc_junk\`).

Hinting column over the 2,105 TrueType/OTF outputs: good 1421 (kept), none 640 (632 auto-hinted),
bad 31 (29 re-hinted), n/a 12 (11 CFF, 1 without outlines). The 31 `bad` verdicts were all
either <25 % of glyphs hinted (27, e.g. 1 of 257) or the render test (4, e.g. AvantGarde-Demi
90 of 310 renders defective, outline exploding to 129 px at 9 ppem). No `good` font was
re-hinted. 10 ttfautohint failures: 7 fsType restricted-license refusals, 2 "broken table"
(Gallary High, Jacofsky - both partial fonts with lost glyph data), 1 "No Unicode character map"
(Kanji B, (3,0) symbol cmap only).

Fixes made from this run (verified on Linux only, ttfautohint 1.8.3):
* ttfautohint is retried with `--symbol` on "No Unicode character map" (Kanji B now hinted) and
  with `--ignore-restrictions` on the fsType refusal (Box, spacejunkXL now hinted; the bit is
  left unchanged and the log notes it).
* Orphan .afm/.pfm files were reported as "metrics companion - processed together with its
  .pfb/.pfa" although no .pfb/.pfa existed; the message now says they are standalone metrics
  files with no font to repair against, copied to `Skipped\`.

## 2026-12-02 (Windows run #5 by the user, same 4,341 files, code at 2df4254)

Identical status totals to run #4. Hinting: 636 auto-hinted (no hinting), 31 re-hinted
(defective), 1421 kept. The fsType retry worked on all 7 fonts (Box, spacejunkXL, ALd3D Skew,
American Donuts, IRENE Bold, Lumpy1, Legacy Regular); the `--symbol` retry ran on Kanji B.
Remaining failures: Gallary High and Jacofsky ("broken table", expected), plus two new
`NOT hinted (ttfautohint output failed verification)` - Kanji B and Legacy Regular, rejected
by `AddFontResourceEx`.

Root cause (reproduced on Linux by diffing the font before/after ttfautohint): both fonts have
only a (3,0) symbol cmap; ttfautohint rebuilds the name table and drops the (3,0) name records,
keeping just (3,1). GDI requires (3,0) name records for a (3,0)-cmap font. All 7 (3,0)-only
fonts in the corpus would hit this whenever ttfautohint runs on them.

Fix: `hinting._restore_name_records` puts back every (platform, encoding, language, nameID)
record that existed before ttfautohint and is missing afterwards (text taken from ttfautohint's
rewrite of the same nameID where it exists, so the version string stays consistent), and
`validate.check_windows_rules` now flags "(3,0) cmap without (3,0) name records" so the Linux
run fails the same way GDI does. Verified on Linux: Kanji B and Legacy Regular now hint and
pass WinRules; the 7-font and 5-font samples behave as before. Not yet run on Windows.

## 2026-12-02 (Windows run #6 by the user, same 4,341 files, code at 8fd4470)

Status totals unchanged (2272 / 12 / 40 / 0 / 95 / 1922). Hinting: 638 auto-hinted (no
hinting), 31 re-hinted, 1421 kept, 2 `NOT hinted (ttfautohint failed)` (Gallary High, Jacofsky -
"broken table", expected). Kanji B and Legacy Regular are now auto-hinted: ttfautohint's output
had 8 / 7 name records restored, and both pass WinGDI and WinGDI+ on Windows 10 (TTFA, fpgm,
prep and per-glyph instructions confirmed in the delivered files). No
`ttfautohint output failed verification` rows remain. The only two verification FAIL rows are the
long-standing partials (eRCos) aosl - empty cmap, Celebration Text Fancy.fon - truncated
resources), unchanged.

## 2026-12-02 (Windows sort tests by the user, 4,204 files, code at 05d0079)

`--sort-s`, `--sort-st`, `--sort-t`, `--sort-ts` and a run without sorting, each over the same
source. File counts per status/type folder matched `repair_report.csv` exactly in every layout
(4,638 output files including Type 1 companions; nothing lost or misplaced). Three defects:

1. Case collision on NTFS: `skipped\` came out as `Skipped\` (pre-sort folder of that name
   still existed) and `Raster\` as `raster\` (source sub-folder of that name). `os.makedirs`
   is a no-op on a case-insensitive file system, so files were moved into the old-case folder.
2. An empty `Skipped\` was left behind by `--sort-t`/`--sort-ts`: `os.walk(topdown=False)`
   returns a stale sub-folder list, so a parent emptied by the walk itself was not removed.
3. `--sort-t` was accepted even after removal, as an argparse prefix abbreviation of `--sort-ts`.

Fixes (commit after 05d0079): the sorted tree is built in a staging folder, the old tree is
pruned with a real recursive emptiness check, then the staging folders are renamed into place
with their exact names; `--sort-t` removed and `allow_abbrev=False`; unknown-format files go to
`Unknown` instead of `TrueType`. Verified on Linux only (a source with `raster\`/`type1\`
sub-folders, an orphan .pfm and a zero-byte file, all three modes plus no-sort). The
case-insensitive behaviour itself cannot be reproduced on Linux - needs a Windows re-run.
