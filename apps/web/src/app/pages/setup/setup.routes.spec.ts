/**
 * Spec for the wizard's route in app.routes.ts: `/setup` matches only for the administrator
 * (adminGuard as canMatch, so nobody else downloads its chunk), loads the page lazily, and
 * has a translated title.
 */

import { routes } from '../../app.routes';
import { adminGuard } from '../../guards/admin.guard';
import { SetupPageComponent } from './setup.component';

describe('the /setup route', () => {
  const route = routes.find((r) => r.path === 'setup');

  it('is guarded by adminGuard with canMatch', () => {
    expect(route?.canMatch).toEqual([adminGuard]);
    expect(route?.canActivate).toBeUndefined();
  });

  it('loads the wizard page lazily, with a translation key as its title', async () => {
    expect(route?.title).toBe('setup.pageTitle');
    expect(await route?.loadComponent?.()).toBe(SetupPageComponent);
  });

  it('comes before the catch-all redirect', () => {
    const paths = routes.map((r) => r.path);
    expect(paths.indexOf('setup')).toBeLessThan(paths.indexOf('**'));
  });
});
