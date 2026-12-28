/** lazyComponent: loads when it is needed, once, and says so when the chunk does not come. */

import { Component, signal } from '@angular/core';
import { TestBed } from '@angular/core/testing';

import { lazyComponent } from './lazy-component.util';

@Component({ template: '' })
class LoadedComponent {}

describe('lazyComponent', () => {
  it('loads once, and only when it is needed', async () => {
    const needed = signal(false);
    const load = vi.fn(() => Promise.resolve(LoadedComponent));
    const lazy = TestBed.runInInjectionContext(() => lazyComponent(needed, load));
    TestBed.tick();
    expect(load).not.toHaveBeenCalled();
    for (const value of [true, false, true]) {
      needed.set(value);
      TestBed.tick();
      await Promise.resolve();
    }
    expect(load).toHaveBeenCalledTimes(1);
    expect(lazy.type()).toBe(LoadedComponent);
    expect(lazy.failed()).toBe(false);
  });

  it('reports a chunk that does not load', async () => {
    const lazy = TestBed.runInInjectionContext(() =>
      lazyComponent(
        () => true,
        () => Promise.reject(new Error('gone')),
      ),
    );
    TestBed.tick();
    await new Promise((resolve) => setTimeout(resolve));
    expect(lazy.type()).toBeNull();
    expect(lazy.failed()).toBe(true);
  });
});
