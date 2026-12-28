/**
 * The translation catalogs (`public/i18n/<lang>/<area>.json`):
 *   - every language has exactly the same keys in every area, so a Dutch
 *     translation can never be missing (or left over);
 *   - no text is empty, and a translation uses the same `{{ params }}` as
 *     its English original;
 *   - every API message code (shared-types) has its text under `errors.*`,
 *     and every agent source and access feature a display name;
 *   - every project document status and failure code has its text under
 *     `projects.*`, and a project snippet's source a display name, as has
 *     the source of a chat's own files (`conversation`, #413);
 *   - `{{ product }}` only appears in texts whose consumers pass it.
 */

import {
  ACCESS_DENIED_CODES,
  ACCESS_FEATURES,
  BUILTIN_AGENT_IDS,
  ANSWER_CODES,
  API_ERROR_CODES,
  AUTH_CALLBACK_ERRORS,
  AUTH_FORBIDDEN_CODES,
  PROJECT_DOCUMENT_ERROR_CODES,
  PROJECT_DOCUMENT_STATUSES,
  SESSION_ERROR_CODES,
  STREAM_ERROR_CODES,
} from '@polder-ai/shared-types';

import { CATALOG_FILES, TRANSLATIONS } from '../../testing/i18n-testing';
import {
  CONFINEMENT_PROBLEM_CODES,
  FOLDER_WARNING_CODES,
  JOB_WHAT_CODES,
  PROFILE_REASON_IDS,
  SELECTION_NOTICE_CODES,
  SELECTION_WARNING_CODES,
  SETUP_JOB_ERROR_CODES,
} from '../pages/setup/setup-texts';
import { ADMIN_ERROR_CODES } from '../services/admin-access.service';
import { AVAILABLE_LANGS, I18N_AREAS } from './i18n.config';

type Tree = Record<string, unknown>;

/** Every leaf of `tree` as `[dotted.key, value]`. */
function leaves(tree: Tree, prefix = ''): [string, unknown][] {
  return Object.entries(tree).flatMap(([name, value]) => {
    const key = prefix ? `${prefix}.${name}` : name;
    return value !== null && typeof value === 'object' && !Array.isArray(value)
      ? leaves(value as Tree, key)
      : [[key, value] as [string, unknown]];
  });
}

function params(text: string): string[] {
  return [...text.matchAll(/\{\{\s*([\w.]+)\s*\}\}/g)].map((m) => m[1]!).sort();
}

/**
 * The texts that may use `{{ product }}`, next to the page titles
 * (`shell.titles.*`). A consumer that does not pass the parameter shows a gap,
 * so add a key here only after checking where it is rendered.
 */
const PRODUCT_KEYS = [
  'admin.libreoffice.intro',
  'admin.libreoffice.noNetworkBlock',
  'admin.libreoffice.notUsed',
  'admin.libreoffice.outcome.offLater',
  'admin.libreoffice.outcome.onLater',
  'admin.libreoffice.outcome.restartFailed',
  'admin.libreoffice.pathHint',
  'admin.libreoffice.stateOff',
  'admin.libreoffice.stateOn',
  'admin.libreoffice.why.body',
  'admin.ocr.intro',
  'admin.ocr.outcome.offLater',
  'admin.ocr.outcome.onLater',
  'admin.ocr.outcome.restartFailed',
  'admin.ocr.stateConfigOff',
  'admin.preview.admission.no',
  'admin.settings.signOutHint',
  'auth.blocked.body',
  'auth.blocked.title',
  'auth.login.loggedOut.body',
  'auth.login.required.body',
  'errors.api.fusion_unavailable',
  'errors.auth.callback.forbidden.body',
  'errors.auth.callback.forbidden.title',
  'errors.chat.fusionUnavailable.body',
  'errors.chat.fusionUnavailable.modelMissing',
  'errors.chat.fusionUnavailable.modelMissingUnnamed',
  'setup.errors.busy',
  'setup.errors.channel_error',
  'setup.errors.invalid',
  'setup.errors.job_not_found',
  'setup.errors.not_ready',
  'setup.errors.timeout',
  'setup.errors.unavailable',
  'setup.job.errors.benchmark_other_model_running',
  'setup.job.errors.benchmark_port_answers',
  'setup.job.errors.folder_contains_protected',
  'setup.job.errors.folder_inside_protected',
  'setup.job.errors.libreoffice_restart_failed',
  'setup.job.errors.libreoffice_unconfined',
  'setup.job.errors.libreoffice_unconfined_not_started',
  'setup.job.errors.ocr_restart_failed',
  'setup.job.errors.pack_not_a_pack',
  'setup.job.errors.pack_version_unsupported',
  'setup.job.errors.reload_failed',
  'setup.job.errors.restart_failed',
  'setup.job.errors.shortcut_not_a_bundle',
  'setup.job.errors.start_menu_not_offered',
  'setup.job.places.data_dir',
  'setup.job.places.installation',
  'setup.job.places.other',
  'setup.pageTitle',
  'setup.pollStopped',
  'setup.setUpAlready',
  'setup.statusProblem',
  'setup.steps.done.title',
  'setup.steps.finish.body',
  'setup.steps.finish.reloading',
  'setup.steps.finish.restartAfterModels',
  'setup.steps.finish.startMenu',
  'setup.steps.finish.startMenuFailed',
  'setup.steps.finish.title',
  'setup.steps.finished.applied',
  'setup.steps.finished.body',
  'setup.steps.finished.changeFolder',
  'setup.steps.finished.changeModels',
  'setup.steps.finished.restart',
  'setup.steps.finished.restartFirst',
  'setup.steps.finished.title',
  'setup.steps.folder.body',
  'setup.steps.folder.ocr',
  'setup.steps.folder.office',
  'setup.steps.hardware.body',
  'setup.steps.hardware.reason.gpu.none',
  'setup.steps.hardware.warnings.hardware_changed',
  'setup.steps.index.body',
  'setup.steps.loading.body',
  'setup.steps.models.downloadBody',
  'setup.steps.models.network.nothingElse',
  'setup.steps.models.packBody',
  'setup.steps.models.repair',
  'setup.steps.no-channel.after',
  'setup.steps.no-channel.body',
  'setup.steps.no-channel.title',
  'setup.steps.session-ended.launcher',
  'setup.steps.unreachable.body',
  'setup.steps.unreachable.title',
];

function lookup(lang: 'en' | 'nl', key: string): unknown {
  return key
    .split('.')
    .reduce<unknown>((node, part) => (node as Tree | undefined)?.[part], TRANSLATIONS[lang]);
}

describe('translation catalogs', () => {
  for (const area of I18N_AREAS) {
    it(`${area}: every language has the same keys, all non-empty strings`, () => {
      const english = new Map(leaves(CATALOG_FILES.en[area] as Tree));
      for (const lang of AVAILABLE_LANGS) {
        const entries = leaves(CATALOG_FILES[lang][area] as Tree);
        expect(entries.map(([key]) => key).sort(), `${lang}/${area}.json keys`).toEqual(
          [...english.keys()].sort(),
        );
        for (const [key, value] of entries) {
          expect(
            typeof value === 'string' && value.trim() !== '',
            `${lang}/${area}.json ${key}`,
          ).toBe(true);
          expect(params(value as string), `${lang}/${area}.json ${key} params`).toEqual(
            params(english.get(key) as string),
          );
        }
      }
    });
  }

  it('uses {{ product }} only where the product name is passed', () => {
    for (const lang of AVAILABLE_LANGS) {
      const keys = leaves(TRANSLATIONS[lang] as Tree)
        .filter(
          ([key, value]) =>
            !key.startsWith('shell.titles.') && params(String(value)).includes('product'),
        )
        .map(([key]) => key);
      expect(keys.sort(), lang).toEqual(PRODUCT_KEYS);
    }
  });

  const codeKeys: [string, string[]][] = [
    ['errors.api', [...API_ERROR_CODES]],
    ['errors.access', [...ACCESS_DENIED_CODES]],
    ['errors.stream', [...STREAM_ERROR_CODES]],
    ['errors.answer', [...ANSWER_CODES]],
    ['errors.admin', [...ADMIN_ERROR_CODES]],
    ['errors.auth.forbidden', [...AUTH_FORBIDDEN_CODES]],
    ['common.sources', [...BUILTIN_AGENT_IDS, 'project', 'incognito', 'conversation']],
    ['chat.sources.type', ['filesystem', 'project', 'conversation', 'incognito']],
    ['projects.status', [...PROJECT_DOCUMENT_STATUSES]],
    ['projects.document.error', [...PROJECT_DOCUMENT_ERROR_CODES]],
    ['common.features', [...ACCESS_FEATURES]],
    ['setup.job.errors', [...SETUP_JOB_ERROR_CODES]],
    ['setup.steps.folder.warnings', [...FOLDER_WARNING_CODES]],
    ['setup.steps.hardware.warnings', [...SELECTION_WARNING_CODES]],
    ['setup.steps.hardware.notices', [...SELECTION_NOTICE_CODES]],
    ['setup.job.whats', [...JOB_WHAT_CODES]],
    ['setup.steps.hardware.profiles', [...PROFILE_REASON_IDS]],
    ['admin.libreoffice.blockProblems', [...CONFINEMENT_PROBLEM_CODES]],
  ];
  for (const [prefix, codes] of codeKeys) {
    it(`has a text for every code under ${prefix}`, () => {
      for (const lang of AVAILABLE_LANGS) {
        for (const code of codes) {
          expect(typeof lookup(lang, `${prefix}.${code}`), `${lang} ${prefix}.${code}`).toBe(
            'string',
          );
        }
      }
    });
  }

  it('has a title and a body for every sign-in callback and session code', () => {
    const prefixes = [
      ...AUTH_CALLBACK_ERRORS.map((code) => `errors.auth.callback.${code}`),
      ...SESSION_ERROR_CODES.map((code) => `errors.auth.session.${code}`),
    ];
    for (const lang of AVAILABLE_LANGS) {
      for (const prefix of prefixes) {
        expect(typeof lookup(lang, `${prefix}.title`), `${lang} ${prefix}.title`).toBe('string');
        expect(typeof lookup(lang, `${prefix}.body`), `${lang} ${prefix}.body`).toBe('string');
      }
    }
  });
});
