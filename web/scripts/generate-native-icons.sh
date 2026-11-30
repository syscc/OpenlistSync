#!/bin/sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
WEB_DIR=$(CDPATH= cd -- "$SCRIPT_DIR/.." && pwd)
INPUT="$WEB_DIR/public/logo.svg"
OUTPUT="$WEB_DIR/dist/native-icons"
FOREGROUND_CONTENT="$OUTPUT/logo_foreground_content.png"
trap 'rm -f "$FOREGROUND_CONTENT"' EXIT

if ! command -v rsvg-convert >/dev/null 2>&1; then
  echo "generate-native-icons: rsvg-convert (librsvg2-bin) is required" >&2
  exit 1
fi

if command -v magick >/dev/null 2>&1; then
  IMAGEMAGICK=magick
elif command -v convert >/dev/null 2>&1; then
  IMAGEMAGICK=convert
else
  echo "generate-native-icons: ImageMagick (magick or convert) is required" >&2
  exit 1
fi

if [ ! -f "$INPUT" ]; then
  echo "generate-native-icons: input SVG not found: $INPUT" >&2
  exit 1
fi

mkdir -p "$OUTPUT"

rsvg-convert -w 512 -h 512 "$INPUT" -o "$OUTPUT/logo.png"
rsvg-convert -w 300 -h 300 "$INPUT" -o "$FOREGROUND_CONTENT"
"$IMAGEMAGICK" "$FOREGROUND_CONTENT" \
  -gravity center -background none -extent 512x512 "$OUTPUT/logo_foreground.png"
"$IMAGEMAGICK" -size 512x512 xc:white "PNG24:$OUTPUT/logo_background.png"
"$IMAGEMAGICK" "$OUTPUT/logo.png" -define icon:auto-resize=16,32,48,64,96,128,256 \
  "$OUTPUT/logo.ico"
