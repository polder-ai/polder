/**
 * The rule of every runtime-settings key (APP_SETTING_KEYS in shared-types) and how a flat key
 * maps onto the nested AppSettings. Each rule takes the raw value and returns the normalized
 * one, or throws an Error whose message says what is wrong; the same validators check the
 * polder.yaml defaults at boot (config/configuration.ts), so a value the UI accepts is a value
 * the file accepts too.
 */

import {
  APP_SETTING_KEYS,
  type AppSettingKey,
  type AppSettings,
  PROJECT_MAX_FILE_SIZE_MB_CEILING,
} from '@polder-ai/shared-types';

import { isLanguage, LANGUAGES } from '../common/answer-texts';
import { ASSISTANT_GENDERS, isAssistantGender, normalizeAssistantName } from '../common/assistant';
import { normalizeHexColor, normalizeProductName } from '../common/branding';
import { PALETTE_THEMES, type PaletteTheme } from '../common/palette';

export type SettingRule = (raw: unknown) => string;

const color: SettingRule = normalizeHexColor;

/**
 * `projects.maxFileSizeMb`: whole MiB from 1 to PROJECT_MAX_FILE_SIZE_MB_CEILING, as a decimal
 * string (`"40"`, also with surrounding white space) or a JSON integer; normalized to the plain
 * decimal string. The web app sends a string, as for every key.
 */
export const normalizeMaxFileSizeMb: SettingRule = (raw) => {
  const text = typeof raw === 'string' ? raw.trim() : typeof raw === 'number' ? String(raw) : '';
  const value = /^[0-9]{1,4}$/.test(text) ? Number(text) : Number.NaN;
  if (!Number.isInteger(value) || value < 1 || value > PROJECT_MAX_FILE_SIZE_MB_CEILING) {
    throw new Error(
      `must be a whole number of megabytes from 1 to ${PROJECT_MAX_FILE_SIZE_MB_CEILING}`,
    );
  }
  return String(value);
};

/**
 * An on/off key: `'true'` or `'false'` (also with surrounding white space), or a JSON boolean;
 * normalized to the string. The web app sends a string, as for every key.
 */
const onOff: SettingRule = (raw) => {
  const text = typeof raw === 'string' ? raw.trim() : typeof raw === 'boolean' ? String(raw) : '';
  if (text !== 'true' && text !== 'false') throw new Error('must be true or false');
  return text;
};

export const SETTING_RULES: Readonly<Record<AppSettingKey, SettingRule>> = {
  'branding.productName': normalizeProductName,
  'branding.colors.light.accent': color,
  'branding.colors.light.secondary': color,
  'branding.colors.dark.accent': color,
  'branding.colors.dark.secondary': color,
  'branding.mascot': onOff,
  'assistant.name': normalizeAssistantName,
  'assistant.gender': (raw) => {
    if (!isAssistantGender(raw)) {
      throw new Error(`must be one of ${ASSISTANT_GENDERS.join(', ')}`);
    }
    return raw;
  },
  language: (raw) => {
    if (!isLanguage(raw)) {
      throw new Error(`must be one of ${LANGUAGES.join(', ')}`);
    }
    return raw;
  },
  'projects.maxFileSizeMb': normalizeMaxFileSizeMb,
  'feedback.enabled': onOff,
};

/** The themes with a brand color among `keys`: the ones the contrast gate checks. */
export function colorThemes(keys: readonly AppSettingKey[]): PaletteTheme[] {
  return PALETTE_THEMES.filter((theme) =>
    keys.some((key) => key.startsWith(`branding.colors.${theme}.`)),
  );
}

export function isAppSettingKey(key: string): key is AppSettingKey {
  return (APP_SETTING_KEYS as readonly string[]).includes(key);
}

/** The value of `key` in `settings`. */
export function settingValue(settings: AppSettings, key: AppSettingKey): string {
  const { branding, assistant } = settings;
  switch (key) {
    case 'branding.productName':
      return branding.productName;
    case 'branding.colors.light.accent':
      return branding.colors.light.accent;
    case 'branding.colors.light.secondary':
      return branding.colors.light.secondary;
    case 'branding.colors.dark.accent':
      return branding.colors.dark.accent;
    case 'branding.colors.dark.secondary':
      return branding.colors.dark.secondary;
    case 'branding.mascot':
      return String(branding.mascot);
    case 'assistant.name':
      return assistant.name;
    case 'assistant.gender':
      return assistant.gender;
    case 'language':
      return settings.language;
    case 'projects.maxFileSizeMb':
      return String(settings.projects.maxFileSizeMb);
    case 'feedback.enabled':
      return String(settings.feedback.enabled);
  }
}

/**
 * A copy of `settings` with `key` set to `value`. `value` must already have passed the key's
 * rule; the casts below rely on that.
 */
export function withSetting(settings: AppSettings, key: AppSettingKey, value: string): AppSettings {
  const next: AppSettings = structuredClone(settings);
  switch (key) {
    case 'branding.productName':
      next.branding.productName = value;
      break;
    case 'branding.colors.light.accent':
      next.branding.colors.light.accent = value;
      break;
    case 'branding.colors.light.secondary':
      next.branding.colors.light.secondary = value;
      break;
    case 'branding.colors.dark.accent':
      next.branding.colors.dark.accent = value;
      break;
    case 'branding.colors.dark.secondary':
      next.branding.colors.dark.secondary = value;
      break;
    case 'branding.mascot':
      next.branding.mascot = value === 'true';
      break;
    case 'assistant.name':
      next.assistant.name = value;
      break;
    case 'assistant.gender':
      next.assistant.gender = value as AppSettings['assistant']['gender'];
      break;
    case 'language':
      next.language = value as AppSettings['language'];
      break;
    case 'projects.maxFileSizeMb':
      next.projects.maxFileSizeMb = Number(value);
      break;
    case 'feedback.enabled':
      next.feedback.enabled = value === 'true';
      break;
  }
  return next;
}
