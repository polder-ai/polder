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
import { formatNumber, IDENTIFIER_PARAMS } from './setup-texts';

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
    ['nl', 'restart', 'Stap 2 van 2: De diensten opnieuw starten.'],
    ['en', 'filesystem-root', 'Step 2 of 2: Saving the documents folder.'],
    ['nl', 'filesystem-root', 'Stap 2 van 2: De documentenmap opslaan.'],
    ['nl', 'configs', 'Stap 2 van 2: De configuratie aanmaken.'],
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

  describe('errors (#261)', () => {
    function failed(over: Partial<SetupJob>): SetupJob {
      return { ...job('filesystem-root'), state: 'failed', ...over };
    }

    async function errorText(lang: 'en' | 'nl', value: SetupJob): Promise<string> {
      TestBed.inject(LanguageService).set(lang);
      const fixture = TestBed.createComponent(SetupJobComponent);
      fixture.componentRef.setInput('job', value);
      await fixture.whenStable();
      fixture.detectChanges();
      const root = fixture.nativeElement as HTMLElement;
      return root.querySelector('[data-testid="job-error-text"]')!.textContent!.trim();
    }

    const inside = failed({
      error:
        "filesystem-root: /srv/polder-data is inside Polder's data directory (/srv/polder-data)",
      errorCode: 'folder_inside_protected',
      errorParams: { path: '/srv/polder-data', place: 'data_dir', where: '/srv/polder-data' },
    });

    it('says an error with a known code in the page language, without the step id', async () => {
      const text = await errorText('nl', inside);
      expect(text).toBe(
        '/srv/polder-data ligt in de gegevensmap van Polder AI (/srv/polder-data), met de eigen configuratie ' +
          'en sleutels van Polder AI. Kies een map daarbuiten.',
      );
    });

    it('writes a number value the way the page language does', async () => {
      const timeout = failed({
        error: 'LibreOffice did not answer within 12.5 s and was stopped',
        errorCode: 'libreoffice_timeout',
        errorParams: { seconds: 12.5 },
      });
      expect(await errorText('nl', timeout)).toBe(
        'LibreOffice antwoordde niet binnen 12,5 s en is gestopt.',
      );
    });

    it.each([
      ['en', 'LibreOffice stopped with status 3221225477.'],
      ['nl', 'LibreOffice stopte met status 3221225477.'],
    ] as const)('writes an exit status without grouping, in %s', async (lang, text) => {
      const exited = failed({
        error: 'LibreOffice stopped with status 3221225477',
        errorCode: 'libreoffice_exit_status',
        errorParams: { status: 3221225477 },
      });
      expect(await errorText(lang, exited)).toBe(text);
    });

    it.each([
      [
        'download_http_error',
        { host: 'huggingface.co', status: 503, attempts: 3 },
        'huggingface.co antwoordde met HTTP-status 503.',
        'huggingface.co answered with HTTP status 503.',
      ],
      [
        'download_sha_mismatch',
        { expected: 'aa', actual: 'bb' },
        'Een gedownload bestand komt niet overeen met zijn controlesom (verwacht aa, ontvangen bb). De download is verwijderd.',
        'A downloaded file does not match its checksum (expected aa, got bb). The download was deleted.',
      ],
      [
        'download_no_space',
        { path: '/models', needed_gb: 5.5, free_gb: 1 },
        'Er is niet genoeg vrije schijfruimte op /models: de modellen hebben 5,5 GB nodig en er is 1 GB vrij. Er is niets gedownload. Maak ruimte vrij, of verplaats de modellenmap naar een schijf met meer ruimte.',
        'There is not enough free disk space on /models: the models need 5.5 GB, and 1 GB is free. Nothing was downloaded. Free up space, or move the models folder to a disk with more room.',
      ],
      [
        'download_host_refused',
        { host: 'example.com' },
        'Een downloadadres voor example.com is geweigerd.',
        'A download address for example.com was refused.',
      ],
      [
        'download_url_malformed',
        {},
        'Een downloadadres is geweigerd, omdat het geen geldig webadres is.',
        'A download address was refused because it is not a valid web address.',
      ],
      [
        'download_network_error',
        { attempts: 1, reason: 'reset' },
        'De download is mislukt door een netwerkfout (pogingen: 1): reset',
        'The download failed because of a network error (attempts: 1): reset',
      ],
      [
        'path_not_absolute',
        { path: 'docs', what: 'other' },
        'docs is geen volledig pad voor dit onderdeel. Geef het volledige pad, bijvoorbeeld C:\\… of /…',
        'docs is not a full path for this item. Give the full path, for example C:\\… or /…',
      ],
      [
        'pack_not_a_pack',
        {},
        'Dit is geen bruikbaar modelpakket van Polder AI.',
        'This is not a usable Polder AI model pack.',
      ],
      [
        'benchmark_server_exited',
        { exit_code: 3221225477 },
        'De inferentieserver stopte tijdens het laden van het model (afsluitcode 3221225477). Het model past mogelijk niet op deze computer.',
        'The inference server stopped while it loaded the model (exit code 3221225477). The model may not fit this computer.',
      ],
      [
        'shortcut_not_a_bundle',
        {},
        'Een snelkoppeling in het Startmenu wordt alleen gemaakt voor een geïnstalleerde Polder AI-bundel.',
        'A Start menu shortcut is made only for an installed Polder AI bundle.',
      ],
    ] as const)(
      'says the %s error of a tool in the page language, without the step id',
      async (code, params, nl, en) => {
        const job = failed({
          error: `step: English with the step id`,
          errorCode: code,
          errorParams: params,
        });
        expect(await errorText('nl', job)).toBe(nl);
        expect(await errorText('en', job)).toBe(en);
      },
    );

    it.each([
      ['folder', 'Voor de map wordt geen apparaatpad geaccepteerd. Geef het gewone pad op.'],
      ['pack', 'Voor het modelpakket wordt geen apparaatpad geaccepteerd. Geef het gewone pad op.'],
      [
        'libreoffice',
        'Voor het LibreOffice-programma wordt geen apparaatpad geaccepteerd. Geef het gewone pad op.',
      ],
      ['other', 'Voor dit onderdeel wordt geen apparaatpad geaccepteerd. Geef het gewone pad op.'],
    ] as const)('words what a refused path is for (%s)', async (what, text) => {
      const job = failed({
        error: 'a device path is not accepted',
        errorCode: 'path_device',
        errorParams: { what },
      });
      expect(await errorText('nl', job)).toBe(text);
    });

    it('groups a number that counts, and never one that names something', () => {
      expect(formatNumber(12345.5, 'nl')).toBe('12.345,5');
      expect(formatNumber(2026, 'nl', 0, false)).toBe('2026');
      expect([...IDENTIFIER_PARAMS]).toEqual(
        expect.arrayContaining(['status', 'port', 'year', 'exit_code']),
      );
    });

    it.each(['en', 'nl'] as const)(
      'shows the English text for an unknown code or none, in %s',
      async (lang) => {
        const unknown = failed({ error: 'download: newer', errorCode: 'from_a_newer_server' });
        expect(await errorText(lang, unknown)).toBe('download: newer');
        const none = failed({ error: 'download: checksum mismatch' });
        expect(await errorText(lang, none)).toBe('download: checksum mismatch');
      },
    );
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
