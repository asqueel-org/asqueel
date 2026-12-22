#!/usr/bin/env bash
# Run in a clean consumer directory, alongside asqueel-rs/bindings/parity.
set -euo pipefail
: "${DIST:?set DIST to the package directory}" "${CARGO_TARGET_DIR:?set CARGO_TARGET_DIR}"
unset ASQUEEL_RAW_ADDON NODE_PATH
(cd "$DIST" && shasum -a 256 -c SHA256SUMS)
echo '{"name":"asqueel-consumer","private":true,"type":"module"}' > package.json
npm install --ignore-scripts --no-audit --no-fund "$DIST"/asqueel-asqueel-js-*.tgz
node --input-type=module <<'JS'
import assert from 'node:assert/strict';
import {rustRaw} from '@asqueel/asqueel-js/rust';
assert.throws(() => rustRaw('', 'sqlite'), /optional @asqueel\/asqueel-compiler/);
JS
node --test test/query-columns.test.js test/composed-reads.test.js
bun test test/query-columns.test.js test/composed-reads.test.js
npm install --ignore-scripts --no-audit --no-fund "$DIST"/asqueel-asqueel-compiler-*.tgz
npm ls --depth=0
export ASQUEEL_TEST_READ_COMPILER=rust_raw
node --test test/query-columns.test.js test/composed-reads.test.js
bun test test/query-columns.test.js test/composed-reads.test.js
target=$(node -p "process.platform + '-' + process.arch")
case "$target" in
    darwin-arm64) ext=dylib ;;
    linux-x64) ext=so ;;
    *) exit 1 ;;
esac
export ASQUEEL_RAW_LIBRARY="$PWD/node_modules/@asqueel/asqueel-compiler/prebuilds/$target/libasqueel_raw.$ext"
test -f "$ASQUEEL_RAW_LIBRARY"
shasum -a 256 "$ASQUEEL_RAW_LIBRARY"
for backend in sqlite postgres; do
    if [[ $backend == postgres ]]; then
        if [[ $target != linux-x64 ]]; then continue; fi
        : "${PARITY_DSN:?set PARITY_DSN}" "${ASQUEEL_TEST_POSTGRES_DATABASE:?set database}"
        node --test test/postgres.test.js
        bun test test/postgres.test.js
    fi
    export PARITY_BACKEND="$backend"
    for runtime in node bun; do
        export ASQUEEL_PARITY_REPORT="$RUNNER_TEMP/$backend-$runtime.json"
        if [[ $runtime == node ]]; then export PARITY_SEED=yes; else export PARITY_SEED=no; fi
        JS_RUNTIME="$runtime" python ../asqueel-rs/bindings/parity/check.py
    done
    cmp "$RUNNER_TEMP/$backend-node.json" "$RUNNER_TEMP/$backend-bun.json"
    shasum -a 256 "$RUNNER_TEMP/$backend-node.json"
done
