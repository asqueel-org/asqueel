'use strict';

const target = process.platform + '-' + process.arch;
if (target !== 'linux-x64' && target !== 'darwin-arm64') {
    throw new Error('Unsupported Asqueel compiler platform: ' + target +
        '. Available builds: Linux x64 (glibc) and macOS arm64.');
}
module.exports = require('./prebuilds/' + target + '/raw.node');
