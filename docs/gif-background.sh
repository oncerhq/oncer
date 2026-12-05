#!/bin/sh
# Renders docs/assets/gif-bg.png, the demo GIF's background: oncer.dev's page
# background (#0A0A0A) with its accent glow, rgba(52, 211, 153, 0.18), fading out
# from the top-right corner.
# Usage: docs/gif-background.sh WIDTH HEIGHT (the tape's Width and Height).
set -eu
w=${1:-1200}
h=${2:-980}
base='10'
glow='0.18*pow(max(0,1-hypot(X-0.92*W,Y-0.08*H)/(0.5*W)),2)'
ffmpeg -v error -y -f lavfi -i "color=c=black:s=${w}x${h},format=rgb24" -frames:v 1 \
  -vf "geq=r='${base}*(1-${glow})+52*${glow}':g='${base}*(1-${glow})+211*${glow}':b='${base}*(1-${glow})+153*${glow}'" \
  docs/assets/gif-bg.png
