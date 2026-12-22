# Asqueel native read compiler

Optional peer for the Rust read path in Asqueel JS. This candidate contains
the Node-API adapter and the matching Rust shared library for Linux x64
(glibc, built on Ubuntu 22.04) and macOS arm64 (deployment target macOS 15).
Install both candidate tarballs together. No install script, compiler,
Python runtime or network download is required by the native binding.

```js
import {rustRaw} from '@asqueel/asqueel-js/rust';
const db = model.queries(adapter, {readCompiler: rustRaw});
const rows = await db.table('app.customer').query('$id,$name').fetch();
```

The native entry uses the asqueel-rust-raw/1 ABI. It is for Node and Bun.
Use the normal JS entry in a browser. Missing or incompatible native code
raises an error when the application requests Rust reads.
