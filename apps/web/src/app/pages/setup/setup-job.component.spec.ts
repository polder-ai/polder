/**
 * Spec for the wizard's job line (SetupJobComponent): a step id of the server shows its name in
 * the page language, an id the page does not know shows as plain text, and both catalogs name
 * every step id (setup.state.ts SETUP_STEP_IDS; tools/tests/test_setup_step_names.py keeps that
 * list in step with the ids tools/setup_jobs.py sends).
 */

import { TestBed } from '@angular/core/testing';
import type { SetupJob } from '@polder-ai/shared-types';

import { CATALOG_FILES } from '../../../testing/i18n-testing';
import { LANG_STORAGE_KEY } from '../../i18n/i18n.config';
import { LanguageService } from '../../i18n/language.service';
import { SetupJobComponent } from './setup-job.component';
import { SETUP_STEP_IDS, stepNameKey } from './setup.state';

function job(step: string): SetupJob {
  return {
    id: 'job-1',
    kind: 'filesystem-root',
    state: 'running',
    progress: {
      step,
      step_index: 2,
      steps: 2,
      model: null,
      file: null,
      phase: null,
      bytes: null,
      total: null,
      rate: null,
      eta: null,
    },
    result: null,
    error: null,
    startedAt: null,
    endedAt: null,
  };
}

async function stepText(lang: 'en' | 'nl', step: string): Promise<string> {
  TestBed.inject(LanguageService).set(lang);
  const fixture = TestBed.createComponent(SetupJobComponent);
  fixture.componentRef.setInput('job', job(step));
  await fixture.whenStable();
  fixture.detectChanges();
  const root = fixture.nativeElement as HTMLElement;
  return root.querySelector('[data-testid="job-step"]')!.textContent!.replace(/\s+/g, ' ').trim();
}

describe('SetupJobComponent step names', () => {
  beforeEach(() => TestBed.configureTestingModule({ imports: [SetupJobComponent] }));
  afterEach(() => localStorage.removeItem(LANG_STORAGE_KEY));

  it.each([
    ['en', 'restart', 'Step 2 of 2: Restarting the services.'],
    ['nl', 'restart', 'Stap 2 van 2: De services opnieuw starten.'],
    ['en', 'filesystem-root', 'Step 2 of 2: Saving the documents folder.'],
    ['nl', 'filesystem-root', 'Stap 2 van 2: De documentenmap opslaan.'],
    ['nl', 'configs', 'Stap 2 van 2: De configuratie schrijven.'],
  ] as const)('shows %s step %s as a name', async (lang, step, text) => {
    expect(await stepText(lang, step)).toBe(text);
  });

  it.each(['en', 'nl'] as const)(
    'shows an unknown step id as it is, never a key, in %s',
    async (lang) => {
      const text = await stepText(lang, 'defragment');
      expect(text).toContain('defragment');
      expect(text).not.toContain('setup.job.steps');
    },
  );

  it('does not treat object keys or a key path as a step id', () => {
    expect(stepNameKey('constructor')).toBeNull();
    expect(stepNameKey('steps.hardware')).toBeNull();
    expect(stepNameKey('')).toBeNull();
  });

  describe('catalogs', () => {
    const ids = (lang: 'en' | 'nl') =>
      Object.keys(
        ((CATALOG_FILES[lang].setup as Record<string, Record<string, unknown>>)['job'] ?? {})[
          'steps'
        ] as Record<string, unknown>,
      );

    it.each(['en', 'nl'] as const)('%s names every step id, and only those', (lang) => {
      expect(ids(lang).sort()).toEqual([...SETUP_STEP_IDS].sort());
    });
  });
});
