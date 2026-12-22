// Every native integration test runs through the public adapter of its runtime.
const driver = process.versions.bun
    ? await import('@asqueel/asqueel-js/adapters/bun')
    : await import('@asqueel/asqueel-js/adapters/node');
export const nativeSQLite = driver.openBunSQLite || driver.openNodeSQLite;

// Default runs still exercise the JS compiler. Native parity runs fail on a missing addon.
export const readOptions = process.env.ASQUEEL_TEST_READ_COMPILER === 'rust_raw'
    ? {readCompiler: (await import('@asqueel/asqueel-js/rust')).rustRaw}
    : {};
