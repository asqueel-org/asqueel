#!/bin/sh
# Usage: sh native/build.sh /path/to/target/release
set -eu
lib=$(cd "$1" && pwd)
cd "$(dirname "$0")"
headers=${NODE_INCLUDE:-$(node -p "require('node:path').resolve(process.execPath, '../../include/node')")}
mkdir -p build
case $(uname -s) in
Darwin)
    cp "$lib/libasqueel_raw.dylib" build/
    install_name_tool -id @loader_path/libasqueel_raw.dylib build/libasqueel_raw.dylib
    codesign --force --sign - build/libasqueel_raw.dylib
    set -- -bundle -undefined dynamic_lookup
    if [ "${ASQUEEL_TARGET_ARCH:-}" = arm64 ]; then
        set -- -arch arm64 "$@"
    fi
    ;;
Linux)
    cp "$lib/libasqueel_raw.so" build/
    set -- -shared -fPIC '-Wl,-rpath,$ORIGIN'
    ;;
*) echo 'Requires Linux or macOS' >&2; exit 1;;
esac
"${CC:-cc}" -std=c11 -O2 -Wall -Wextra -Werror -I"$headers" "$@" raw.c -Lbuild -lasqueel_raw -o build/raw.node
