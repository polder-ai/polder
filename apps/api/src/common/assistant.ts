/**
 * The assistant persona: the top-level `assistant` section of `polder.yaml` (`name`, `gender`),
 * shared with fusion.
 *
 * - `name` (default "Berta") is what the assistant answers when asked who it is (see
 *   assistant-intent.ts) and what fusion's prompt introduces it as (`FusionRequest.persona`).
 *   It reaches a prompt, so it is held to a narrow alphabet: after NFC normalization, 1 to 24
 *   characters, the first a letter or digit, the rest letters, digits, spaces and `. ' -`. That
 *   rules out newlines, control and format characters (zero-width, bidi overrides) and the
 *   markup characters `<>[]{}`. Fusion applies the same rule
 *   (services/fusion/src/polder_fusion/persona.py) and checks again.
 * - `gender` (`female`, `male` or `neutral`, default `female`) is validated but not used yet: UI
 *   texts refer to the assistant by name, never by a pronoun, and the gender never goes into a
 *   prompt.
 *
 * No runtime imports: configuration.ts imports this file, and the TypeORM CLI loads that.
 */

export const ASSISTANT_GENDERS = ['female', 'male', 'neutral'] as const;
export type AssistantGender = (typeof ASSISTANT_GENDERS)[number];

export interface AssistantConfig {
  name: string;
  gender: AssistantGender;
}

export const DEFAULT_ASSISTANT: Readonly<AssistantConfig> = { name: 'Berta', gender: 'female' };

/** Longest name, in code points after NFC normalization. */
export const ASSISTANT_NAME_MAX_LENGTH = 24;

const ASSISTANT_NAME_PATTERN = /^[\p{L}\p{N}][\p{L}\p{N} .'-]*$/u;

/**
 * DI token holding a reader (SettingSource) of the effective `AssistantConfig`: the runtime
 * setting, else polder.yaml.
 */
export const GATEWAY_ASSISTANT = Symbol('GATEWAY_ASSISTANT');

/**
 * Returns `raw` NFC-normalized, or throws an Error saying why it is not a valid name. The
 * message starts with what is wrong, so callers can prefix the key (`assistant.name`).
 */
export function normalizeAssistantName(raw: unknown): string {
  if (typeof raw !== 'string') {
    throw new Error(`must be a string, got ${JSON.stringify(raw)}`);
  }
  const name = raw.normalize('NFC');
  const length = [...name].length;
  if (length < 1 || length > ASSISTANT_NAME_MAX_LENGTH) {
    throw new Error(
      `must be 1 to ${ASSISTANT_NAME_MAX_LENGTH} characters, got ${length}: ${visible(name)}`,
    );
  }
  if (!ASSISTANT_NAME_PATTERN.test(name)) {
    throw new Error(
      'must start with a letter or digit and contain only letters, digits, spaces and . \' -, ' +
        `got ${visible(name)}`,
    );
  }
  return name;
}

/**
 * `value` quoted for an error message, with control, format and separator characters (newline,
 * zero-width, bidi overrides) written as `\u` escapes so they show up instead of acting.
 */
function visible(value: string): string {
  return JSON.stringify(value).replace(
    /[\p{C}\p{Zl}\p{Zp}]/gu,
    (c) => `\\u${(c.codePointAt(0) ?? 0).toString(16).padStart(4, '0')}`,
  );
}

/** True when `value` is one of ASSISTANT_GENDERS. */
export function isAssistantGender(value: unknown): value is AssistantGender {
  return typeof value === 'string' && (ASSISTANT_GENDERS as readonly string[]).includes(value);
}
