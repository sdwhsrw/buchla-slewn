---
name: schematic-redraw
description: Use when a KiCad schematic is unreadable and must be redrawn without changing the circuit (every pin a short stub to a label, ad-hoc custom symbols, one huge sheet, often AI-generated), or when a board has a schematic-src/ folder and its schematic needs any change. Also use when asked to "clean up", "make readable", "reorganise into sheets" or "replace symbols with official ones" in an existing KiCad schematic.
---

# Schematic redraw

## Overview

The schematic is **generated** from a small set of human-editable source files (`schematic-src/`):
parts and fields in `parts.csv`, one YAML file per sheet saying which pin goes to which net and where
each part sits. Scripts do the risky mechanical work (pull the netlist, check symbol pins against
footprint pads, place, wire, write KiCad files, render, prove nothing changed). You do the judgment:
the sheet split, the symbol choice, where each part goes, and the notes.

**Core rule:** the circuit never changes by accident. `verify.py` compares the generated netlist with
the source and, on the first conversion, with the original schematic: same refs, footprints,
values, fields, DNP flags and pin-to-pin connections. Nothing is done until it says `OK`.

After the first conversion the source files are the truth. Never edit the generated `.kicad_sch`;
edit the source and regenerate. `generate.py` refuses to overwrite a schematic someone edited by hand.

## When not to use

- The schematic is already readable and only needs a small edit: use `kicad-schematic`.
- New design work (choosing parts, changing the circuit): design it first, then come here to draw it.
- Where this skill's drawing rules conflict with `kicad-schematic` (which prefers label wiring and
  big single sheets), this skill wins for boards that have a `schematic-src/`.

## Scripts

All in `scripts/` next to this file; run with `python3` (or `bash` for `render.sh`). `$S` = this
skill's folder, `src` = the board's `schematic-src/` folder (normally `hw/<board>/schematic-src`).

| Step | Command |
|---|---|
| First conversion: source skeleton | `python3 $S/scripts/extract.py hw/<board>/<board>.kicad_pro hw/<board>/schematic-src` |
| Symbol candidates per part | `python3 $S/scripts/symbols.py suggest <src>` |
| Download LCSC symbols | `python3 $S/scripts/symbols.py fetch <src> C180425 C207399 ...` |
| Draw a connector no library has | `python3 $S/scripts/symbols.py connector <src> J1 <SymbolName>` |
| Check symbols against footprints | `python3 $S/scripts/symbols.py check <src>` |
| Generate the schematic | `python3 $S/scripts/generate.py <src>` (`--force` only per step 4 below) |
| Prove the circuit is unchanged | `python3 $S/scripts/verify.py <src> [--against <src>/original.net]` |
| Look at every page | `bash $S/scripts/render.sh hw/<board>/<board>.kicad_sch out/redraw 90` then Read the PNGs |

Source format: [references/source-format.md](references/source-format.md).
Layout and drawing rules: [references/layout.md](references/layout.md). Read both before writing modules.

## First conversion

1. **Branch and check.** Work on a new git branch. No `.lck` next to the files (KiCad has them open).
   Read `PROJECT.md`, the board's docs and the schematic itself until you can explain each block.
2. **Extract.** Run `extract.py`. It writes `original.net` (the reference; keep it), `parts.csv`
   (every field exactly as now), `board.yaml` (power nets are a *guess*: review them) and one module
   per existing sheet with the existing symbols.
3. **Prove the pipeline first.** `generate.py <src> --force`, then `verify.py <src> --against
   <src>/original.net`. It must print OK twice before you redesign anything. The pages look
   mechanical at this point; that is expected.
4. **Symbols.** Fill the `Symbol` column of `parts.csv`: official KiCad library first
   (`/usr/share/kicad/symbols`), then LCSC/EasyEDA via `fetch` using the part's LCSC number, then
   `connector` for a connector nobody has. Run `symbols.py check`: no problems allowed. Its list of
   changed pin names is for you to read: check that each pad still does what the new symbol draws
   (diode and LED polarity, op-amp + and -, transistor pins). If a library symbol's pin numbers do
   not match the footprint pads, choose another symbol; never renumber the footprint.
5. **Plan the sheets.** One sheet per function, signal flowing left to right; the root sheet is a
   block diagram (sheet symbols only, wired to each other). Repeated identical circuits become one
   module used several times (`refs:` per copy), but only if every copy is identical in
   `parts.csv` (`generate.py` refuses otherwise).
6. **Checkpoint: show the human** the sheet list (what goes on each page and why) and the symbol
   map (old symbol → new symbol and source, plus any drawn symbols), before laying out pages.
   Change it while it is cheap.
7. **Lay out and wire** each module (see layout.md). Then loop: `generate.py` → read the notes it
   prints → `render.sh` → Read each PNG → move parts → again. Stop when every page passes the review
   list in layout.md. A note like `net X drawn with labels (not wired): no path to grid [x, y]`
   means parts block the way: move them; only list a net under `labels:` when wiring it would cross
   the page.
8. **Notes.** Each frame gets 1–3 lines: what the block does and where key values come from, taken
   from the project's own documents and part Description fields. Anything you worked out from the
   circuit yourself ends with `〔推断〕` (or `(inferred)` in an English project). Never contradict the
   project's documents; put conflicts in the report instead.
9. **Verify and check.** `verify.py <src> --against <src>/original.net` must print OK twice. Then
   `tools/scripts/check.sh <board>`. Schematic parity errors are expected until the human updates
   the PCB (step 10); every other new ERC item is either fixed with a PWR_FLAG / no-connect or listed
   in the report. Never add ERC exclusions or lower severities to hide errors.
10. **Old sheet files.** `generate.py` lists `.kicad_sch` files it did not write. After the first
    conversion these are the old sheets; nothing references them any more (the root is rewritten).
    `git rm` them so KiCad and `check.sh` do not see stale sheets; never delete one that a sheet
    in the source still names.
11. **Hand-off.** Do not touch the `.kicad_pcb`. Tell the human to open the board in KiCad and run
    *Tools → Update PCB from Schematic* with *Re-link footprints to schematic symbols based on their
    reference designators* ticked. Footprints and tracks do not move; net names, sheet paths and pad
    pin names update. Then rerun `check.sh` for parity.
12. **Report** (below). Commit the source, the generated files and the new symbol libraries.

## Later changes

1. Before editing, save the current netlist:
   `kicad-cli sch export netlist --format kicadsexpr -o out/redraw/before.net hw/<board>/<board>.kicad_sch`.
2. Edit `parts.csv` and the module YAML; run `generate.py <src>`.
3. `verify.py <src>` must print `source vs generated schematic: OK` (one line; the second line only
   appears with `--against`). Then `verify.py <src> --against out/redraw/before.net`: its
   "original vs generated" differences are your change list. Every line must be something you meant
   to change; report them.
4. `render.sh` and look at the touched pages; `check.sh <board>`. A new part makes DRC parity report
   it until the human runs Update PCB.

If `generate.py` says a schematic changed since it was generated, someone edited it in KiCad: show
the human the difference (`git diff` on that file), copy what they want into the source, then
`--force`.

Scratch output (renders, netlists) goes in `out/redraw/` (git-ignored). `check.sh` only checks
boards under `hw/`; elsewhere run `kicad-cli sch erc` yourself.

## Report

Write it for the human, in the project's language:
- the sheet list (page number, title, what is on it);
- symbol sources: official / LCSC (with LCSC id) / drawn by `connector` (check these by hand);
- every pin-name change from `symbols.py check` that matters for polarity or function;
- `verify.py` output and `check.sh` results; remaining ERC items with one line each;
- every note marked inferred, so the human can check them one by one;
- design concerns noticed but not acted on;
- the PCB update instructions (step 10) and which files changed (so they can reload KiCad).

## Red flags

| Thought | Reality |
|---|---|
| "I'll just fix this in the .kicad_sch" | The next generation throws it away. Edit the source. |
| "--force to get past the hand-edit check" | Only after the edits are copied into the source or the human said to drop them. |
| "verify differs only on a pin or two, close enough" | A difference is a different circuit. Find it. |
| "Labels everywhere is faster" | That is the unreadable schematic you are replacing. Move parts until wires fit. |
| "The symbol's pin names are different but the numbers match" | Numbers decide the copper; names decide what readers believe. Read the drawing. |
| "Renumber / re-annotate for neatness" | References are in the BOM, placement files and docs. Keep them. |
| "This note is obviously true" | If no document says it, mark it inferred. |
| "Update the PCB myself" | The PCB belongs to the human; tell them how. |
