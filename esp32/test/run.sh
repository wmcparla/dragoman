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
  "-D$(grep -o 'CJSON_NESTING_LIMIT=[0-9]*' ../CMakeLists.txt)" \
  test.c ../main/{agent,config,json_out,packet,payload,rtl8370,update_auth}.c "$C/cJSON.c" "$OUT/libmbed.a" -lm -o "$OUT/test"
gcc -std=gnu17 -g -O1 -Wall -Wextra -Wno-unused-parameter -fsanitize=address,undefined -fno-sanitize-recover=all stp_test.c ../main/stp.c -o "$OUT/stp"
gcc -std=gnu17 -g -O1 -Wall -Wextra -Wno-unused-parameter -Wno-missing-field-initializers -fsanitize=address,undefined -fno-sanitize-recover=all -Istub -I"$M/include" \
  access_test.c ../main/{access,radius}.c "$OUT/libmbed.a" -o "$OUT/access"
K=$IDF_PATH/components H=$IDF_PATH/components/esp_http_client
gcc -std=gnu17 -D_GNU_SOURCE -g -O1 -Wall -Wextra -Wno-unused-parameter -Wno-missing-field-initializers -Wno-sign-compare -Wno-unused-variable -fsanitize=address,undefined -fno-sanitize-recover=all \
  -Istub -I"$H/include" -I"$H/lib/include" -I"$K/http_parser" -I"$K/tcp_transport/include" -I"$K/esp-tls" -I"$K/esp_common/include" -I"$M/include" \
  post_test.c ../main/post.c "$H/esp_http_client.c" "$H"/lib/http_{header,utils}.c "$K/http_parser/http_parser.c" -o "$OUT/post"
"$OUT/access"
"$OUT/stp"
"$OUT/post"
python3 -c 'import sys; sys.path.insert(0, "../tools"); import update
open(sys.argv[1] + "/request.bin", "wb").write(update.request(bytes(range(32)), bytes(200 - i for i in range(32)), b"\xe9" * 5000))' "$OUT"
(cd "$OUT" && ./test)
echo "$OUT"
