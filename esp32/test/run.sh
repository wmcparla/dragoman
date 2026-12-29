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
gcc -std=gnu17 -g -O1 -Wall -Wextra -Wno-unused-parameter -Wno-missing-field-initializers -fsanitize=address,undefined -fno-sanitize-recover=all -Istub -I"$M/include" \
  door_test.c ../main/{door,access,radius}.c "$OUT/libmbed.a" -o "$OUT/door"
gcc -std=gnu17 -g -O1 -Wall -Wextra -Wno-unused-parameter -Wno-missing-field-initializers -fsanitize=address,undefined -fno-sanitize-recover=all -Istub -I"$M/include" \
  update_test.c ../main/update_auth.c "$OUT/libmbed.a" -o "$OUT/update"
gcc -std=gnu17 -g -O1 -Wall -Wextra -c -Istub ../main/watch.c -o "$OUT/watch.o"
gcc -std=gnu17 -g -O1 -Wall -Wextra -Wno-unused-parameter -Wno-missing-field-initializers -Wno-pointer-to-int-cast -fsanitize=address,undefined -fno-sanitize-recover=all -Istub \
  -DCONFIG_DRAGOMAN_WATCH=1 tree_test.c ../main/{tree,stp}.c "$OUT/watch.o" -o "$OUT/tree"
K=$IDF_PATH/components H=$IDF_PATH/components/esp_http_client
gcc -std=gnu17 -D_GNU_SOURCE -g -O1 -Wall -Wextra -Wno-unused-parameter -Wno-missing-field-initializers -Wno-sign-compare -Wno-unused-variable -fsanitize=address,undefined -fno-sanitize-recover=all \
  -Istub -I"$H/include" -I"$H/lib/include" -I"$K/http_parser" -I"$K/tcp_transport/include" -I"$K/esp-tls" -I"$K/esp_common/include" -I"$M/include" \
  post_test.c ../main/post.c "$H/esp_http_client.c" "$H"/lib/http_{header,utils}.c "$K/http_parser/http_parser.c" -o "$OUT/post"
"$OUT/access"
for others in 0 20 40; do for restarted in 0 1; do for faults in 0 2; do "$OUT/door" $others $restarted $faults; done; done; done
"$OUT/stp"
"$OUT/tree"
"$OUT/post"
"$OUT/update"
python3 -c 'import sys; sys.path.insert(0, "../tools"); import update
open(sys.argv[1] + "/request.bin", "wb").write(update.request(bytes(range(32)), bytes(200 - i for i in range(32)), b"\xe9" * 5000))' "$OUT"
(cd "$OUT" && ./test)
echo "$OUT"
