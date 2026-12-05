#!/bin/sh
# Renders docs/assets/gif-bg.png, the demo GIF's background: a dark diagonal
# gradient (#0A0A0A to #151515) with a faint mint glow in the top-right corner.
# Usage: docs/gif-background.sh WIDTH HEIGHT (the tape's Width and Height).
set -eu
w=${1:-1200}
h=${2:-980}
base='(10+11*(X+Y)/(W+H))'
glow='0.10*pow(max(0,1-hypot(X-0.92*W,Y-0.08*H)/(0.5*W)),2)'
ffmpeg -v error -y -f lavfi -i "color=c=black:s=${w}x${h},format=rgb24" -frames:v 1 \
  -vf "geq=r='${base}*(1-${glow})+110*${glow}':g='${base}*(1-${glow})+231*${glow}':b='${base}*(1-${glow})+183*${glow}'" \
  docs/assets/gif-bg.png
