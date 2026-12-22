# Native reads and grammar inspection

This directory pins the Asqueel Rust compiler sources and the PostgreSQL
optimizer used by the Python bindings. It is included in the source
distribution so a native build never depends on sibling working trees.
The crate versions identify the Rust components, independently of the Python
package version. Keep the two Cargo lockfiles for the binaries and the
optimizer test lockfile in sync with their respective manifests.

From the Python repository root, set CARGO_TARGET_DIR outside the checkout
and run the following commands with a recent stable Rust compiler.

```sh
cargo build --locked --release --manifest-path native/bindings/Cargo.toml --lib
cargo build --locked --release --manifest-path native/inspect/Cargo.toml
cargo test --locked --release --manifest-path native/bindings/optimizer/Cargo.toml
```

The Python build accepts ASQUEEL_BUILD_LIBRARY and ASQUEEL_BUILD_INSPECTOR.
Set both to absolute paths under the Cargo release directory. Without these
settings the build produces the portable Python wheel.

## One compiler for Rust, Python and JavaScript

The compatibility baseline is Python 0.11.1. Make compiler changes in
asqueel-rs. The Python sdist carries a pinned copy so it builds offline
from a checkout without sibling repositories. Do not edit the copy directly.

From the Python checkout, import a reviewed change with
`python scripts/sync_compiler.py --source ../asqueel-rs --write`.
Review the diff, including the dependency locks and compiler.sha256.json.
The command refuses local snapshot changes and unexpected removals.
Run without --write to compare both checkouts. Without --source it checks
the standalone copy against its manifest, including added or missing files.

The shared ABI is asqueel-rust-raw/1. Run asqueel-rs/bindings/verify.sh
on a hosted runner to build once, exercise the native SQLite driver and
load the same library through Python ctypes and Node-API.

The npm binding is an optional peer of Asqueel JS. The hosted packaging
workflow in asqueel-js takes the reviewed Rust and Python revisions and
checks the snapshot before compiling. Its installed-package test loads
the library shipped inside the npm tarball from both Python and JS.
The PostgreSQL parity corpus runs separately from the optimizer tests.
