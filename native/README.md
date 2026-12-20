# Native reads and grammar inspection

This directory pins the Asqueel Rust compiler sources and the PostgreSQL
optimizer used by the Python 0.11.0 bindings. It is included in the source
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
