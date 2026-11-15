/**
 * A setting the gateway reads at request time.
 *
 * The runtime settings (settings/settings.service.ts) can change while the gateway runs, so the
 * DI tokens GATEWAY_LANGUAGE and GATEWAY_ASSISTANT hold a reader of the effective value rather
 * than the value itself. Services call `readSetting()` per request. A plain value is accepted
 * too, so specs can build a service with a fixed one.
 */

export type SettingSource<T> = T | (() => T);

/** The current value of `source`. */
export function readSetting<T extends object | string>(source: SettingSource<T>): T {
  return typeof source === 'function' ? (source as () => T)() : source;
}
