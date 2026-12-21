/**
 * Jest config for the @polder-ai/api package.
 *
 * Uses ts-jest for TypeScript transformation and resolves the workspace
 * `@polder-ai/shared-types` path mapping to its source. No real network
 * calls are made — clients are mocked at the global fetch boundary.
 *
 * The NestJS 12 packages are ESM-only. The specs stay CommonJS and load them
 * through Jest's require(esm) support, which needs Node.js 24.9+ and the
 * `--experimental-vm-modules` flag; the `test` script passes that flag. It also checks the
 * Node.js version first (scripts/check-node.mjs), so an older Node stops with a clear message.
 */

/** @type {import('jest').Config} */
module.exports = {
  preset: 'ts-jest',
  testEnvironment: 'node',
  rootDir: '.',
  // Use testRegex (string regex on absolute paths) instead of testMatch
  // (micromatch glob). testMatch with `**` skips dot-segments by default,
  // which breaks when the workspace lives inside a `.claude/` worktree.
  testRegex: '(^|/)(src|test)/.+\\.spec\\.ts$',
  moduleFileExtensions: ['ts', 'js', 'json'],
  moduleNameMapper: {
    '^@polder-ai/shared-types$': '<rootDir>/../../packages/shared-types/src/index.ts',
  },
  transform: {
    '^.+\\.ts$': [
      'ts-jest',
      {
        tsconfig: '<rootDir>/tsconfig.spec.json',
        // 151002: ts-jest notice for `module: nodenext` without
        // isolatedModules. Outside ESM mode ts-jest compiles to CommonJS
        // anyway, so the notice is noise; type errors are still reported.
        diagnostics: { ignoreCodes: [151002] },
      },
    ],
  },
  testPathIgnorePatterns: ['/node_modules/', '/dist/'],
  // The migration specs open real SQLite files and run the whole chain; on a cold Windows
  // runner that takes longer than Jest's 5 s default, so they flaked there.
  testTimeout: 30_000,
  clearMocks: true,
  // Every worker holds its own TypeScript program and the Nest modules of the specs it ran, so
  // the memory of the run grows with the number of workers. By default Jest starts one worker
  // per core minus one, and with other test runs active on the same machine that ran out of
  // memory. Half the cores is enough to keep the run short; a worker that grew past the limit
  // is restarted between two spec files instead of growing further. `--maxWorkers` on the
  // command line still wins.
  maxWorkers: '50%',
  workerIdleMemoryLimit: '1GB',
};
