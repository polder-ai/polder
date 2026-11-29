/**
 * projectsAuthFactory: the filesystem agent's projects credential from
 * POLDER_FILESYSTEM_PROJECTS_TOKEN, the variable taken out of the environment in every case (no
 * child process inherits it), and one warning about a missing or bad value that never shows it.
 */

import { inspect } from 'node:util';

import { Logger } from '@nestjs/common';

import { PROJECTS_TOKEN_ENV, projectsAuthFactory } from './projects.module';

const FAKE_TOKEN = 'fake-projects-token-for-tests';

describe('projectsAuthFactory', () => {
  let warn: jest.SpyInstance;

  beforeEach(() => {
    warn = jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
  });
  afterEach(() => warn.mockRestore());

  it('reads POLDER_FILESYSTEM_PROJECTS_TOKEN', () => {
    expect(PROJECTS_TOKEN_ENV).toBe('POLDER_FILESYSTEM_PROJECTS_TOKEN');
  });

  it('builds the bearer header and removes the variable', () => {
    const vars: NodeJS.ProcessEnv = { [PROJECTS_TOKEN_ENV]: FAKE_TOKEN, OTHER: 'kept' };
    const auth = projectsAuthFactory(vars);
    expect(auth?.header()).toBe(`Bearer ${FAKE_TOKEN}`);
    expect(vars).toEqual({ OTHER: 'kept' });
    expect(warn).not.toHaveBeenCalled();
  });

  it('never shows the token when the credential is inspected or serialized', () => {
    const auth = projectsAuthFactory({ [PROJECTS_TOKEN_ENV]: FAKE_TOKEN });
    expect(inspect(auth, { depth: 10, showHidden: true })).not.toContain(FAKE_TOKEN);
    expect(JSON.stringify(auth)).not.toContain(FAKE_TOKEN);
  });

  it.each([
    ['too short', 'short'],
    ['white space', 'fake token with spaces in it'],
    ['a header break', `${FAKE_TOKEN}\r\nX-Injected: 1`],
    ['too long', 'a'.repeat(513)],
  ])('rejects a malformed value (%s), warns once without it, and removes it', (_why, value) => {
    const vars: NodeJS.ProcessEnv = { [PROJECTS_TOKEN_ENV]: value };
    expect(projectsAuthFactory(vars)).toBeNull();
    expect(vars).toEqual({});
    expect(warn).toHaveBeenCalledTimes(1);
    expect(String(warn.mock.calls[0]?.[0])).toContain(PROJECTS_TOKEN_ENV);
    expect(String(warn.mock.calls[0]?.[0])).not.toContain(value);
  });

  it('warns once when the variable is not set, and not at all while projects are off', () => {
    expect(projectsAuthFactory({})).toBeNull();
    expect(warn).toHaveBeenCalledTimes(1);
    const vars: NodeJS.ProcessEnv = { [PROJECTS_TOKEN_ENV]: 'short' };
    expect(projectsAuthFactory(vars, false)).toBeNull();
    expect(vars).toEqual({});
    expect(warn).toHaveBeenCalledTimes(1);
  });
});
