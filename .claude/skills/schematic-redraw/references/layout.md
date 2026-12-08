# Layout and drawing rules

## Page

| Paper | Grid units (1.27 mm) | Usable |
|---|---|---|
| A4 | 234 × 165 | x 8–226, y 8–157 |
| A3 | 331 × 234 | x 8–323, y 8–226 |
| A2 | 468 × 331 | x 8–460, y 8–323 |

The title block fills the bottom-right corner (about 96 × 38 units): keep it free. The module
`note` sits at the top left (about 2–4 lines), so start frames at y ≥ 22.

## Rules every page follows

- Signal flows left to right: inputs and ports on the left, outputs on the right.
- Real wires between the parts of a block. Labels only between pages (ports) or when listed under
  `labels:` because a wire would have to cross the page.
- Rails and ground are power symbols (rails up, ground down). Use `wired:` for the rail a page
  creates (power entry, switched supply) so its path is visible.
- Decoupling capacitors stand next to the part they serve, top pin on the rail.
- One frame per functional block, with a title and a 1–3 line note.
- A3 or smaller. If a page does not fit, split the module.
- Repeated identical circuits: one module, several `sheets:` entries.

## Symbol orientation

Pin positions are relative to `at`, in grid units, at `rot: 0`:

| Symbol | Pins at rot 0 | Turn it |
|---|---|---|
| `Device:R`, `Device:C` | 1 top (0,−3), 2 bottom (0,+3) | `rot: 90`: 1 left, 2 right; `rot: 270`: 1 right |
| Op-amp unit (TLV9064 A–D) | + (−6,−2), − (−6,+2), out (+6,0) | `mirror: x` puts − on top |
| SOT-23 MOSFET (AO3400A) | G (−4,0), D (+2,−4), S (+2,+4) | `mirror: x` puts S on top (P-FET high side) |
| `Connector_Generic:Conn_01xNN` | pins on the left (−4, …) | `mirror: y` puts them on the right |

For anything else, look at `symbols.py check` output or render the page and read it.

## Working loop

1. Place the main part of a block, then its neighbours along the signal path; leave 6–10 grid
   units between parts for wires.
2. `generate.py` prints a note for every net it could not wire (with the grid point it could not
   reach) and every place a label had no room. Fix those first. How the generator works, so you
   know what to move:
   - Parts, sheet symbols, texts and labels are placed first; power symbols next, beside their
     pins; then nets are wired **shortest first**, each one avoiding everything already drawn.
   - A wire may cross another net straight through but never runs along it, never turns on it and
     never touches its pins. So a net that fails is usually boxed in: its pin faces a part, a power
     symbol, text, or a pin row that earlier (shorter) nets already cross densely.
   - Fixes, in order: give the reported pin room (move its part or the neighbour by 4–8 units),
     change which side the pin faces (`rot`, `mirror`), move a fixed port label (`at`) so it does
     not point into text, and only then list the net under `labels:`.
   - A note that a port label "points into a part or text" means wires cannot leave it at all.
3. `render.sh`, then Read each changed page at ~90 dpi. Zoom in by rendering at 150 dpi if needed.

## Review list (each page)

- [ ] Every block can be followed left to right without searching for label names.
- [ ] No text overlaps a wire, a symbol or other text; no part sits on a frame border.
- [ ] Wires do not run along symbol edges or through crowded pin rows when there is room elsewhere.
- [ ] Each frame has a title and a note; inferred notes are marked.
- [ ] Power symbols point the right way (rails up, ground down) wherever possible.
- [ ] `generate.py` printed no "drawn with labels" notes you did not intend.
