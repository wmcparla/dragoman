#!/bin/bash
# Tests on a PC. Needs gcc and an ESP-IDF tree (IDF_PATH) for its mbedTLS and cJSON. Leaves small.bin and big.bin for check.py in $OUT.
set -euo pipefail
cd "$(dirname "$0")"
OUT=${OUT:-$(mktemp -d)}
M=$IDF_PATH/components/mbedtls/mbedtls C=$IDF_PATH/components/json/cJSON
if [ ! -f "$OUT/libmbed.a" ]; then
  ls "$M"/library/*.c | xargs -P 16 -I{} sh -c 'gcc -O1 -c -I"$1/include" -I"$1/library" "$2" -o "$3/$(basename "$2" .c).o"' _ "$M" {} "$OUT"
  ar rcs "$OUT/libmbed.a" "$OUT"/*.o
fi
gcc -std=gnu17 -g -O1 -Wall -Wextra -Wno-unused-parameter -Wno-missing-field-initializers -fsanitize=address,undefined -fno-sanitize-recover=all -Istub -I"$C" -I"$M/include" \
  test.c ../main/{agent,config,json_out,packet,payload,rtl8370,update_auth}.c "$C/cJSON.c" "$OUT/libmbed.a" -lm -o "$OUT/test"
gcc -std=gnu17 -g -O1 -Wall -Wextra -Wno-unused-parameter -fsanitize=address,undefined -fno-sanitize-recover=all stp_test.c ../main/stp.c -o "$OUT/stp"
gcc -std=gnu17 -g -O1 -Wall -Wextra -Wno-unused-parameter -Wno-missing-field-initializers -fsanitize=address,undefined -fno-sanitize-recover=all -Istub -I"$M/include" \
  access_test.c ../main/{access,radius}.c "$OUT/libmbed.a" -o "$OUT/access"
"$OUT/access"
"$OUT/stp"
python3 -c 'import sys; sys.path.insert(0, "../tools"); import update
open(sys.argv[1] + "/request.bin", "wb").write(update.request(bytes(range(32)), bytes(200 - i for i in range(32)), b"\xe9" * 5000))' "$OUT"
(cd "$OUT" && ./test)
echo "$OUT"
