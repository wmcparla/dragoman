#!/bin/bash
# Compiles carrier.c for the 8051 in the switch chip and writes it into main/carrier_code.h. Needs SDCC (4.5.0 was used) and its makebin; SDCC_SHARE for one that is not
# installed system-wide.
set -euo pipefail
cd "$(dirname "$0")"
T=$(mktemp -d)
trap 'rm -rf "$T"' EXIT
P=${SDCC_SHARE:-/usr/share/sdcc}
sdcc -mmcs51 --model-small --opt-code-size -I "$P/include" -I "$P/include/mcs51" -L "$P/lib/small" --xram-loc 0x1200 --code-size 0x3000 -o "$T/carrier.ihx" carrier.c
makebin -p "$T/carrier.ihx" "$T/carrier.bin"
{
  echo "// Made by carrier/build.sh from carrier/carrier.c."
  echo "#pragma once"
  echo "#include <stdint.h>"
  echo "static const uint8_t CARRIER[] = {"
  od -An -v -tu1 -w24 "$T/carrier.bin" | sed 's/^ *//; s/  */,/g; s/$/,/; s/^/    /'
  echo "};"
} > ../main/carrier_code.h
echo "$(stat -c %s "$T/carrier.bin") bytes"
