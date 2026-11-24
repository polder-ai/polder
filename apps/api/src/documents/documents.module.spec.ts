/**
 * documentToolsAuthFactory: the document-tools credential from POLDER_DOCUMENT_TOOLS_TOKEN
 * (#120), the variable taken out of the environment in every case (no child process inherits
 * it), and one warning about a missing or bad value that never shows the value.
 */

import { inspect } from 'node:util';

import { Logger } from '@nestjs/common';

import { DOCUMENT_TOOLS_TOKEN_ENV, documentToolsAuthFactory } from './documents.module';

const FAKE_TOKEN = 'fake-document-tools-token-for-tests';

describe('documentToolsAuthFactory', () => {
  let warn: jest.SpyInstance;

  beforeEach(() => {
    warn = jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
  });

  afterEach(() => warn.mockRestore());

  it('builds the bearer header and removes the variable', () => {
    const vars: NodeJS.ProcessEnv = { [DOCUMENT_TOOLS_TOKEN_ENV]: FAKE_TOKEN, OTHER: 'kept' };
    const auth = documentToolsAuthFactory(vars);
    expect(auth?.header()).toBe(`Bearer ${FAKE_TOKEN}`);
    expect(vars).toEqual({ OTHER: 'kept' });
    expect(warn).not.toHaveBeenCalled();
  });

  it('never shows the token when the credential is inspected or serialized', () => {
    const auth = documentToolsAuthFactory({ [DOCUMENT_TOOLS_TOKEN_ENV]: FAKE_TOKEN });
    expect(auth).not.toBeNull();
    expect(inspect(auth, { depth: 10, showHidden: true })).not.toContain(FAKE_TOKEN);
    expect(JSON.stringify(auth)).not.toContain(FAKE_TOKEN);
    expect(String(auth)).not.toContain(FAKE_TOKEN);
  });

  it.each([
    ['too short', 'short'],
    ['white space', 'fake token with spaces in it'],
    ['a header break', `${FAKE_TOKEN}\r\nX-Injected: 1`],
    ['too long', 'a'.repeat(513)],
  ])('rejects a malformed value (%s), warns once without it, and removes it', (_why, value) => {
    const vars: NodeJS.ProcessEnv = { [DOCUMENT_TOOLS_TOKEN_ENV]: value, OTHER: 'kept' };
    expect(documentToolsAuthFactory(vars)).toBeNull();
    expect(vars).toEqual({ OTHER: 'kept' });
    expect(warn).toHaveBeenCalledTimes(1);
    const message = String(warn.mock.calls[0]?.[0]);
    expect(message).toContain(DOCUMENT_TOOLS_TOKEN_ENV);
    expect(message).not.toContain(value);
    expect(message).not.toContain(FAKE_TOKEN);
  });

  it('warns once when the variable is not set', () => {
    expect(documentToolsAuthFactory({})).toBeNull();
    expect(warn).toHaveBeenCalledTimes(1);
    expect(String(warn.mock.calls[0]?.[0])).toContain(DOCUMENT_TOOLS_TOKEN_ENV);
  });
});
