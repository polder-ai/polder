/**
 * controlChannelClientFactory: a client from POLDER_CONTROL_URL and POLDER_CONTROL_TOKEN in
 * single-user mode only, the variables taken out of the environment in every mode (no child
 * process inherits the token), and a warning about bad values that never shows the token.
 */

import { Logger } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';

import { ControlChannelClient } from './control-channel.client';
import { controlChannelClientFactory } from './setup.module';
import { FAKE_TOKEN } from './setup.test-utils';

const SINGLE_USER = new ConfigService({ identity: {} });
const OIDC = new ConfigService({ identity: { keycloak: { enabled: true } } });

describe('controlChannelClientFactory', () => {
  let warn: jest.SpyInstance;

  beforeEach(() => {
    warn = jest.spyOn(Logger.prototype, 'warn').mockImplementation(() => undefined);
  });

  afterEach(() => warn.mockRestore());

  const env = (): NodeJS.ProcessEnv => ({
    POLDER_CONTROL_URL: 'http://127.0.0.1:41234',
    POLDER_CONTROL_TOKEN: FAKE_TOKEN,
    OTHER: 'kept',
  });

  it('builds a client in single-user mode and removes both variables', () => {
    const vars = env();
    const client = controlChannelClientFactory(SINGLE_USER, vars);
    expect(client).toBeInstanceOf(ControlChannelClient);
    expect(vars).toEqual({ OTHER: 'kept' });
  });

  it('builds nothing under OIDC, and still removes both variables', () => {
    const vars = env();
    expect(controlChannelClientFactory(OIDC, vars)).toBeNull();
    expect(vars).toEqual({ OTHER: 'kept' });
  });

  it('warns about an unusable channel without the token, and removes the variables', () => {
    const vars = { ...env(), POLDER_CONTROL_URL: 'http://example.com:80' };
    expect(controlChannelClientFactory(SINGLE_USER, vars)).toBeNull();
    expect(vars).toEqual({ OTHER: 'kept' });
    expect(warn).toHaveBeenCalledTimes(1);
    expect(String(warn.mock.calls[0]?.[0])).not.toContain(FAKE_TOKEN);
  });

  it('is silent when run-all set no channel', () => {
    expect(controlChannelClientFactory(SINGLE_USER, {})).toBeNull();
    expect(warn).not.toHaveBeenCalled();
  });
});
