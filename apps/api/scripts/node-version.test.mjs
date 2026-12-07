/**
 * Tests for `node-version.mjs` and `check-node.mjs`.
 *
 * The pure check is called directly. The entry point runs as a child process; its expected result
 * depends on the Node.js that runs the tests, so the test is right on any version. No network and
 * no files outside the repository are touched.
 */

import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import { describe, it } from 'node:test';
import { fileURLToPath } from 'node:url';
import { MIN_NODE, nodeVersionProblem } from './node-version.mjs';

const SCRIPT = fileURLToPath(new URL('./check-node.mjs', import.meta.url));

describe('nodeVersionProblem', () => {
  for (const current of ['22.22.3', '23.11.0', '24.8.0', '', 'garbage']) {
    it(`rejects ${JSON.stringify(current)}`, () => {
      const message = nodeVersionProblem(current, '26');
      assert.equal(typeof message, 'string');
      assert.ok(message.includes('24.9'));
      assert.ok(message.includes('.node-version'));
      assert.ok(message.includes(current || 'unknown'));
    });
  }

  for (const current of ['24.9.0', '24.15.0', '25.0.0', '26.14.0', 'v26.14.0']) {
    it(`accepts ${current}`, () => {
      assert.equal(nodeVersionProblem(current, '26'), null);
    });
  }

  it('names the recommended major when given', () => {
    assert.equal(
      nodeVersionProblem('22.22.3', '26'),
      'Node.js 22.22.3 cannot run the API tests: they need Node.js 24.9 or newer. ' +
        'Use the version in .node-version (Node.js 26).',
    );
  });

  it('omits the parenthetical without a recommended major', () => {
    for (const major of [undefined, null, '']) {
      const message = nodeVersionProblem('22.22.3', major);
      assert.ok(!message.includes('(Node.js'));
      assert.ok(message.endsWith('Use the version in .node-version.'));
    }
  });
});

describe('check-node.mjs', () => {
  it('matches the running Node.js version', () => {
    const [major, minor] = process.versions.node.split('.').map(Number);
    const supported =
      major > MIN_NODE.major || (major === MIN_NODE.major && minor >= MIN_NODE.minor);
    const result = spawnSync(process.execPath, [SCRIPT], { encoding: 'utf8' });
    if (supported) {
      assert.equal(result.status, 0);
      assert.equal(result.stderr, '');
    } else {
      assert.equal(result.status, 1);
      assert.ok(
        result.stderr.includes(`Node.js ${process.versions.node} cannot run the API tests`),
      );
    }
  });
});
