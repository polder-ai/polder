/**
 * A component in a chunk of its own, for `NgComponentOutlet`.
 *
 * Not `@defer`: its runtime would add as much to the initial bundle as a small component keeps out
 * of the page's chunk.
 */

import { type Signal, type Type, effect, signal, untracked } from '@angular/core';

export interface LazyComponent<T> {
  /** The component; null until it has loaded. */
  readonly type: Signal<Type<T> | null>;
  /** The chunk did not load, for example because the server is gone. */
  readonly failed: Signal<boolean>;
}

/** Loads the component the first time `needed` holds. Call it in an injection context. */
export function lazyComponent<T>(
  needed: () => boolean,
  load: () => Promise<Type<T>>,
): LazyComponent<T> {
  const type = signal<Type<T> | null>(null);
  const failed = signal(false);
  let started = false;
  effect(() => {
    if (!needed() || started) {
      return;
    }
    started = true;
    untracked(() => {
      load().then(
        (loaded) => type.set(loaded),
        () => failed.set(true),
      );
    });
  });
  return { type: type.asReadonly(), failed: failed.asReadonly() };
}
