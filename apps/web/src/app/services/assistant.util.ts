/**
 * The assistant's name, for UI texts that refer to the assistant: they use
 * the name through a `{{ assistant }}` parameter, never a pronoun, so every
 * configured gender reads right.
 *
 * The name is the gateway's `assistant.name` (polder.yaml), delivered as
 * `assistantName` with the capabilities. Kept apart from
 * {@link CapabilitiesService} like CURRENT_ACCESS (`access.util.ts`): this
 * module imports nothing of the app, so components can read the name without
 * depending on the capabilities load and its HTTP client.
 */

import { InjectionToken, type WritableSignal, signal } from '@angular/core';

/**
 * The assistant's name: `null` until the capabilities have loaded one (or
 * when the gateway predates `assistantName`). Only CapabilitiesService
 * writes it.
 */
export const ASSISTANT_NAME = new InjectionToken<WritableSignal<string | null>>('ASSISTANT_NAME', {
  providedIn: 'root',
  factory: () => signal<string | null>(null),
});

/** The name from a capabilities response, or null when it carries none. */
export function assistantNameOf(caps: { assistantName?: unknown }): string | null {
  const name = caps.assistantName;
  return typeof name === 'string' && name.trim() !== '' ? name : null;
}
