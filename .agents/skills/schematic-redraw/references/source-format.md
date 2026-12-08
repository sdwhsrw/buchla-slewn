# Schematic source format

A board's `schematic-src/` folder (next to the `.kicad_pro`) holds:

```
board.yaml      project settings, power nets, symbol libraries
parts.csv       one row per part: symbol, value, footprint, every field
root.yaml       the root sheet (a module); other *.yaml are modules it uses
original.net    the netlist before the first conversion (reference for verify.py; keep it)
.generated.json hashes of the files generate.py wrote (hand-edit guard; commit it)
.expected.json  the netlist the source describes (written by generate.py, read by verify.py)
```

Positions are in **grid units of 1.27 mm** (50 mil), always integers. `[0, 0]` is the top-left
corner of the page; x grows right, y grows down.

## board.yaml

```yaml
project: EaselCapture          # writes EaselCapture.kicad_sch as the root sheet
rev: T2.10                     # title block revision on every page
root: root.yaml
parts: parts.csv
libraries:                     # project symbol libraries (paths relative to the project folder);
  EaselCapture_lcsc: EaselCapture_lcsc.kicad_sym   # generate.py adds them to sym-lib-table
power:                         # nets drawn as power symbols; the key is the exact net name
  GND: power:GND               # (keep names that netclass rules in the .kicad_pro match)
  D3V3: power:+3V3             # the symbol only sets the drawing; the net name is the key
  WR_LED_V: power:VCC
globals: [SOME_NET]            # optional: nets joined by global labels instead of ports (avoid)
```

## parts.csv

Columns: `Reference, Symbol, Value, Footprint, Datasheet, Description, DNP, ExcludeFromBOM,
ExcludeFromBoard`, then one column per extra field (`LCSC`, `MPN`, ...). An empty extra cell means
the part does not have that field. `DNP` / `Exclude...`: `yes` or empty. `Symbol` is a library id
(`Device:R`, `EaselCapture_lcsc:PCM2900CDBR`). Everything except `Symbol` is copied into the
schematic exactly; `verify.py` checks it.

## Module files

```yaml
title: 写回通道              # page title (title block)
paper: A4                   # A4 / A3 / A2 / A1 / A0
file: WriteChannel.kicad_sch   # generated file name (root: always <project>.kicad_sch)
note: |-                    # text in the top-left corner of the page
  ...
ports:                      # hierarchical labels: how this sheet connects to its parent
  PWM: input                # short form: direction only, label placed on a pin automatically
  TARGET: {dir: output, at: [168, 66], side: right}
parts:
  R2000: {at: [30, 60], rot: 90, pins: [PWM, LP]}
  U2100A: {at: [74, 58], mirror: x, pins: {"+": GND, "-": SUM, "1": OUT}}
  U2100E: {at: [250, 60], pins: {V+: D3V3, V-: GND}}
arrays:                     # fill in "at" for many parts at once
  - {at: [60, 40], step: [8, 0], rot: 0, parts: [R701, R702, R703, R704]}
sheets:                     # child sheets placed on this page
  - name: "写回 0 · 19a"     # unique on this page
    module: write_channel.yaml
    at: [80, 40]
    size: [80, 4]           # optional; default fits the pins
    ports: {PWM: WR_PWM0, TARGET: TAP_EG_DUR_CV}   # child port -> net on this page (default: same name)
    refs: {Rin: R2000, Uamp: U2100A}                # part key in the child -> reference for this copy
    note: "GP6 → 19a"       # text under the sheet symbol
frames:                     # dashed box with a bold title and a note, around a block
  - {title: PWM 低通, from: [20, 30], to: [56, 84], note: "..."}
notes:
  - {at: [20, 200], text: "...", size: 1.27, bold: false}
labels: [AU_VDDI]           # nets drawn with labels on purpose (not wired)
wired: [RAW5, PICO_IN]      # power nets drawn as wires on this page (one power symbol)
flags:                      # PWR_FLAG for ERC, where a rail is created (connector, regulator)
  - {net: RAW5, at: [40, 190]}
show_names: all             # or a list: print net names on wires
```

### Parts

- The key is the reference (`R2000`), plus a unit letter for multi-unit symbols (`U2100A`,
  `U2100E` for the power unit). Every unit of a multi-unit part must be placed somewhere.
- In a module used several times, keys are role names (`Rin`, `Uamp`) and every `sheets:` entry
  maps each role to a reference with `refs:`.
- `at` is the symbol origin; `rot` 0/90/180/270 (counter-clockwise); `mirror: x` (flip top/bottom)
  or `mirror: y` (flip left/right).
- `pins` as a list gives nets for pins 1, 2, 3, ... in order (only when the pins are numbered 1..n).
  As a map, the key is a pin number, a unique pin name, or, on a multi-unit symbol, the pin number
  of unit A (mapped to the same position on the placed unit). Pins not listed get a no-connect flag.
- Net names are free text but must be quoted when YAML would read them as something else
  (`"yes"`, `"no"`, `"on"`, `"+5V"`, names with `:` or `#`).

### Nets and scope

- A name in `board.yaml` `power:` is one global net everywhere (power symbol at each pin).
- A name in the module's `ports:` connects to the parent through the sheet pin.
- Any other name is local to that sheet (and to each copy of a module used several times).
- Hidden pins stacked under a visible pin (e.g. extra GND pins) take the visible pin's net.
