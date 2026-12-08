#!/usr/bin/env bash
# Render every page of a KiCad schematic to PNG for visual review.
# usage: bash render.sh <project.kicad_sch> <out dir> [dpi]
set -euo pipefail
sch=$1; out=$2; dpi=${3:-110}
mkdir -p "$out"
rm -f "$out"/page-*.png
kicad-cli sch export pdf --black-and-white=false -o "$out/schematic.pdf" "$sch" >/dev/null 2>&1 \
  || kicad-cli sch export pdf -o "$out/schematic.pdf" "$sch" >/dev/null
gs -q -dNOPAUSE -dBATCH -sDEVICE=png16m -r"$dpi" -dTextAlphaBits=4 -dGraphicsAlphaBits=4 \
  -sOutputFile="$out/page-%02d.png" "$out/schematic.pdf"
ls "$out"/page-*.png
