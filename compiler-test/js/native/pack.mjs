// Run on a hosted builder after combining the two approved platform builds.
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {copyFileSync, readFileSync, mkdirSync, writeFileSync} from 'node:fs';
import {createHash} from 'node:crypto';
import {resolve} from 'node:path';
import {fileURLToPath} from 'node:url';

const root = fileURLToPath(new URL('../', import.meta.url));
const dir = resolve(root, 'native/npm');
const out = resolve(process.argv[2] ?? 'dist');
mkdirSync(out, {recursive: true});
const manifest = path => JSON.parse(readFileSync(resolve(path, 'package.json')));
const peer = manifest(dir);
assert.equal(manifest(root).peerDependencies[peer.name], peer.version);
const binaries = ['linux-x64/raw.node', 'linux-x64/libasqueel_raw.so',
    'darwin-arm64/raw.node', 'darwin-arm64/libasqueel_raw.dylib'].map(p => 'prebuilds/' + p);
for (const name of ['LICENSE', 'NOTICE']) copyFileSync(resolve(root, name), resolve(dir, name));
const checksums = [];
for (const cwd of [dir, root]) {
    const [tar] = JSON.parse(execFileSync('npm', ['pack', '--ignore-scripts', '--json',
        '--pack-destination', out], {cwd, encoding: 'utf8'}));
    const files = tar.files.map(f => f.path);
    if (cwd === dir) {
        assert.deepEqual(files.sort(), [...binaries, 'index.cjs', 'package.json', 'LICENSE',
            'NOTICE', 'README.md'].sort());
    } else {
        assert(files.includes('src/rust-raw.js'));
        assert(!files.some(path => path.startsWith('native/') || /\.(node|so|dylib)$/.test(path)));
    }
    const hash = createHash('sha256').update(readFileSync(resolve(out, tar.filename))).digest('hex');
    checksums.push(hash + '  ' + tar.filename);
}
writeFileSync(resolve(out, 'SHA256SUMS'), checksums.join('\n') + '\n');
console.log(checksums.join('\n'));
