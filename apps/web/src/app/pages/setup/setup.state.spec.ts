/**
 * Spec for the setup wizard's state machine and polling (setup.state.ts): the step for every
 * status the gateway can report, the services the finish step waits for, the profile
 * choices, the path pre-check, the progress numbers, the stored job id, and the Poller's
 * interval and stop conditions (fake timers).
 */

import {
  type AppSettingsResponse,
  SETUP_JOB_ID_PATTERN,
  type SetupHardwareResult,
  type SetupJob,
  type SetupStatus,
} from '@polder-ai/shared-types';

import {
  JOB_POLL_MS,
  MAX_POLL_BACKOFF_MS,
  Poller,
  type PollResult,
  type PollTimers,
  SETUP_JOB_STORAGE_KEY,
  STATUS_POLL_MS,
  STATUS_POLL_STOPS,
  type StatusView,
  type WizardMemory,
  answerLanguageUpdate,
  deriveStep,
  downloadFigures,
  pollFailure,
  folderWarnings,
  formatBytes,
  formatDateTime,
  formatDuration,
  formatGigabytes,
  foundPacks,
  hardwareResult,
  initialMemory,
  modelProfile,
  notRecommended,
  packSearchFailure,
  pastedPath,
  proposedAnswerLanguage,
  pathProblem,
  pathReason,
  percentDone,
  profileChoices,
  readJobId,
  repairingModels,
  serviceFailures,
  servicesReady,
  splitPath,
  storeJobId,
} from './setup.state';

function status(over: Partial<SetupStatus> = {}): SetupStatus {
  return {
    channel: { available: true, mode: 'setup' },
    state: 'models-missing',
    profile: { recorded: false, id: null },
    models: { verified: false },
    configs: { present: false },
    folder: { state: 'sample', path: '/srv/polder/sample' },
    reload: { state: 'idle', profile: null, error: null, startedAt: null, endedAt: null },
    services: [{ name: 'api', state: 'running', health: 'ok' }],
    ...over,
  };
}

const READY_SERVICES: SetupStatus['services'] = [
  { name: 'api', state: 'running', health: 'ok' },
  { name: 'filesystem-agent', state: 'running', health: 'ok' },
  { name: 'inference', state: 'running', health: 'ok' },
  { name: 'embedding-shared', state: 'running', health: 'ok' },
];

function reload(state: 'idle' | 'running' | 'succeeded' | 'failed'): SetupStatus['reload'] {
  return { state, profile: null, error: null, startedAt: null, endedAt: null };
}

function view(s: SetupStatus | null, over: Partial<StatusView> = {}): StatusView {
  return { status: s, signIn: false, sessionEnded: false, failed: false, ...over };
}

function memory(over: Partial<WizardMemory> = {}): WizardMemory {
  return { ...initialMemory(), ...over };
}

const ready = (over: Partial<SetupStatus> = {}): SetupStatus =>
  status({
    state: 'ready',
    profile: { recorded: true, id: 'cpu-16gb' },
    models: { verified: true },
    configs: { present: true },
    ...over,
  });

const running = (over: Partial<SetupStatus> = {}): SetupStatus =>
  ready({ channel: { available: true, mode: 'running' }, ...over });

describe('deriveStep', () => {
  it.each<[string, StatusView, WizardMemory, string]>([
    ['no answer yet', view(null), memory(), 'loading'],
    ['a failed first request', view(null, { failed: true }), memory(), 'unreachable'],
    [
      'a 401/403: the admin session ended',
      view(ready(), { sessionEnded: true }),
      memory({ runningJob: 'download-models' }),
      'session-ended',
    ],
    [
      'a 404 from the setup API (sign-in on)',
      view(status(), { signIn: true }),
      memory(),
      'sign-in',
    ],
    [
      'no control channel',
      view(status({ channel: { available: false, mode: null }, state: null })),
      memory(),
      'no-channel',
    ],
    ['models missing, nothing chosen', view(status()), memory(), 'hardware'],
    ['an unknown state', view(status({ state: 'unknown' })), memory(), 'hardware'],
    [
      'a mode run-all did not name',
      view(status({ channel: { available: true, mode: null } })),
      memory(),
      'hardware',
    ],
    ['a running hardware job', view(status()), memory({ runningJob: 'hardware' }), 'hardware'],
    [
      'models missing, profile confirmed',
      view(status()),
      memory({ profileId: 'cpu-16gb' }),
      'models',
    ],
    ['a running download', view(status()), memory({ runningJob: 'download-models' }), 'models'],
    ['a running pack import', view(status()), memory({ runningJob: 'import-pack' }), 'models'],
    ['configs missing', view(status({ state: 'configs-missing' })), memory(), 'models'],
    ['ready with the sample folder', view(ready()), memory(), 'branding'],
    [
      'ready without a folder',
      view(ready({ folder: { state: 'missing', path: null } })),
      memory(),
      'branding',
    ],
    ['ready, branding passed', view(ready()), memory({ brandingDone: true }), 'folder'],
    [
      'ready, sample kept',
      view(ready()),
      memory({ brandingDone: true, folderDone: true }),
      'finish',
    ],
    [
      'ready, folder set',
      view(ready({ folder: { state: 'set', path: '/docs' } })),
      memory(),
      'finish',
    ],
    [
      'ready, folder edited by hand',
      view(ready({ folder: { state: 'edited', path: '/docs' } })),
      memory(),
      'finish',
    ],
    ['a running folder job', view(ready()), memory({ runningJob: 'filesystem-root' }), 'folder'],
    [
      'the folder step reopened',
      view(ready({ folder: { state: 'set', path: '/docs' } })),
      memory({ reopen: 'folder' }),
      'folder',
    ],
    [
      'the branding step reopened',
      view(ready({ folder: { state: 'set', path: '/docs' } })),
      memory({ reopen: 'branding' }),
      'branding',
    ],
    ['finish requested', view(ready()), memory({ finishRequested: true }), 'finish'],
    [
      'a reload under way (after a page reload)',
      view(ready({ reload: reload('running') })),
      memory(),
      'finish',
    ],
    [
      'a reload under way beats a reopened step',
      view(ready({ reload: reload('running') })),
      memory({ reopen: 'folder' }),
      'finish',
    ],
    ['a failed reload', view(ready({ reload: reload('failed') })), memory(), 'finish'],
    [
      'a failed reload, folder reopened',
      view(ready({ reload: reload('failed') })),
      memory({ reopen: 'folder' }),
      'folder',
    ],
    ['set up before (running, no reload in this run)', view(running()), memory(), 'finished'],
    [
      'finished here, services not up yet',
      view(running({ reload: reload('succeeded') })),
      memory({ finishRequested: true }),
      'finish',
    ],
    [
      'finished here, services up',
      view(running({ reload: reload('succeeded'), services: READY_SERVICES })),
      memory({ finishRequested: true }),
      'index',
    ],
    [
      'finished here, the wait skipped',
      view(running({ reload: reload('succeeded') })),
      memory({ finishRequested: true, waitSkipped: true }),
      'index',
    ],
    [
      'finished here and indexing started',
      view(running({ reload: reload('succeeded'), services: READY_SERVICES })),
      memory({ finishRequested: true, indexRequested: true }),
      'done',
    ],
    [
      'opened during this run, services coming up',
      view(running({ reload: reload('succeeded') })),
      memory(),
      'finish',
    ],
    [
      'opened during this run, services up',
      view(running({ reload: reload('succeeded'), services: READY_SERVICES })),
      memory(),
      'finished',
    ],
    [
      'a folder change after setup',
      view(running({ reload: reload('succeeded') })),
      memory({ finishRequested: true, runningJob: 'filesystem-root' }),
      'finished',
    ],
    [
      'a refused download after setup',
      view(running()),
      memory({ profileId: 'cpu-16gb' }),
      'finished',
    ],
    [
      'never indexed, opened after a restart, services up',
      view(running({ indexStarted: false, services: READY_SERVICES })),
      memory(),
      'index',
    ],
    [
      'never indexed, opened after a restart, services coming up',
      view(running({ indexStarted: false })),
      memory(),
      'finish',
    ],
    [
      'never indexed, opened after a restart, the wait skipped',
      view(running({ indexStarted: false })),
      memory({ waitSkipped: true }),
      'index',
    ],
    [
      'never indexed, opened during this run, services up',
      view(running({ reload: reload('succeeded'), indexStarted: false, services: READY_SERVICES })),
      memory(),
      'index',
    ],
    [
      'never indexed, indexing started from this page',
      view(running({ indexStarted: false, services: READY_SERVICES })),
      memory({ indexRequested: true }),
      'done',
    ],
    [
      'indexed before, opened after a restart',
      view(running({ indexStarted: true, services: READY_SERVICES })),
      memory(),
      'finished',
    ],
    [
      'indexed before, opened during this run, services up',
      view(running({ reload: reload('succeeded'), indexStarted: true, services: READY_SERVICES })),
      memory(),
      'finished',
    ],
    [
      'never indexed, but no profile recorded',
      view(
        running({
          indexStarted: false,
          profile: { recorded: false, id: null },
          services: READY_SERVICES,
        }),
      ),
      memory(),
      'finished',
    ],
    [
      'never indexed, a folder change after setup',
      view(running({ indexStarted: false, services: READY_SERVICES })),
      memory({ runningJob: 'filesystem-root' }),
      'finished',
    ],
  ])('%s → %s', (_label, v, m, expected) => {
    expect(deriveStep(v, m)).toBe(expected);
  });

  describe('running mode, the recorded profile misses a model after an update (#422)', () => {
    // apple-silicon-32gb recorded under beta.3; beta.4 gave it Qwen3.5-9B, not on disk.
    const missing = (over: Partial<SetupStatus> = {}): SetupStatus =>
      running({
        state: 'models-missing',
        profile: { recorded: true, id: 'apple-silicon-32gb' },
        models: { verified: false, missing: ['Qwen3.5-9B-Q4_K_M.gguf'] },
        services: READY_SERVICES.map((s) =>
          s.name === 'inference' ? { ...s, state: 'stays down', health: 'down' as const } : s,
        ),
        ...over,
      });

    it.each<[string, StatusView, WizardMemory, string]>([
      ['indexed before', view(missing({ indexStarted: true })), memory(), 'models'],
      ['never indexed', view(missing({ indexStarted: false })), memory(), 'models'],
      ['an older run-all (no indexStarted)', view(missing()), memory(), 'models'],
      [
        'after this page finished the setup',
        view(missing({ reload: reload('succeeded') })),
        memory({ finishRequested: true }),
        'models',
      ],
      [
        'the download runs (the files arrive: ready before the job ends)',
        view(running({ indexStarted: true })),
        memory({ runningJob: 'download-models' }),
        'models',
      ],
      [
        'the pack import runs',
        view(missing({ indexStarted: true })),
        memory({ runningJob: 'import-pack' }),
        'models',
      ],
      [
        'run-all reloads after the job',
        view(running({ indexStarted: true, reload: reload('running') })),
        memory(),
        'finish',
      ],
      [
        'the reload failed',
        view(running({ indexStarted: true, reload: reload('failed') })),
        memory(),
        'finish',
      ],
      [
        'reloaded, the model still loads',
        view(running({ indexStarted: true, reload: reload('succeeded') })),
        memory(),
        'finish',
      ],
      [
        'reloaded, everything answers, indexed before',
        view(
          running({ indexStarted: true, reload: reload('succeeded'), services: READY_SERVICES }),
        ),
        memory(),
        'finished',
      ],
      [
        'reloaded, everything answers, never indexed',
        view(
          running({ indexStarted: false, reload: reload('succeeded'), services: READY_SERVICES }),
        ),
        memory(),
        'index',
      ],
      [
        'no profile recorded (nothing to install for)',
        view(missing({ profile: { recorded: false, id: null } })),
        memory(),
        'finished',
      ],
    ])('%s → %s', (_label, v, m, expected) => {
      expect(deriveStep(v, m)).toBe(expected);
    });

    it('installs the recorded profile, whatever the page remembers', () => {
      expect(modelProfile(missing(), memory({ profileId: 'cpu-16gb' }))).toBe('apple-silicon-32gb');
      expect(repairingModels(missing())).toBe(true);
      expect(repairingModels(status())).toBe(false);
    });
  });

  it('keeps the last status when a later request fails', () => {
    expect(deriveStep(view(ready(), { failed: true }), memory())).toBe('branding');
  });

  it('stops status polling only where the status no longer matters', () => {
    expect([...STATUS_POLL_STOPS].sort()).toEqual(['done', 'finished', 'session-ended', 'sign-in']);
  });
});

describe('modelProfile', () => {
  it('prefers the confirmed profile, then the recorded one', () => {
    const recorded = status({ profile: { recorded: true, id: 'cpu-8gb' } });
    expect(modelProfile(recorded, memory({ profileId: 'cpu-16gb' }))).toBe('cpu-16gb');
    expect(modelProfile(recorded, memory())).toBe('cpu-8gb');
    expect(modelProfile(status(), memory())).toBeNull();
  });
});

describe('services', () => {
  it('is ready when the documents agent, the model and the embeddings answer', () => {
    expect(servicesReady(running({ services: READY_SERVICES }))).toBe(true);
    const down = READY_SERVICES.map((s) =>
      s.name === 'inference' ? { ...s, health: 'down' as const } : s,
    );
    expect(servicesReady(running({ services: down }))).toBe(false);
    expect(servicesReady(running({ services: READY_SERVICES.slice(0, 3) }))).toBe(false);
  });

  it('names a service run-all gave up on, or does not run, once the reload succeeded', () => {
    const services: SetupStatus['services'] = [
      { name: 'filesystem-agent', state: 'stays down', health: 'down' },
      { name: 'inference', state: 'restarting', health: 'down' },
    ];
    expect(serviceFailures(running({ reload: reload('succeeded'), services }))).toEqual([
      'filesystem-agent',
      'embedding-shared',
    ]);
    expect(serviceFailures(running({ reload: reload('running'), services }))).toEqual([]);
  });
});

describe('profileChoices and hardwareResult', () => {
  const result = {
    profile_id: 'cpu-16gb',
    profile_to_use: null,
    candidates: [
      { profile_id: 'gpu-24gb', score: 3, matched: [] },
      { profile_id: 'cpu-16gb', score: 2, matched: [] },
    ],
  } as unknown as SetupHardwareResult;

  it('puts the recommendation first, then each serving candidate once', () => {
    expect(profileChoices(result)).toEqual(['cpu-16gb', 'gpu-24gb']);
    expect(profileChoices({ ...result, profile_to_use: 'gpu-24gb' })).toEqual([
      'gpu-24gb',
      'cpu-16gb',
    ]);
  });

  it('lists a smaller serving profile after the candidates and tells it is not recommended', () => {
    const withSmaller = {
      ...result,
      candidates: [
        ...result.candidates,
        { profile_id: 'cpu-4gb', score: 1, matched: [], recommended: false },
      ],
    } as SetupHardwareResult;

    expect(profileChoices(withSmaller)).toEqual(['cpu-16gb', 'gpu-24gb', 'cpu-4gb']);
    expect(notRecommended(withSmaller, 'cpu-4gb')).toBe(true);
    expect(notRecommended(withSmaller, 'cpu-16gb')).toBe(false);
    expect(notRecommended(withSmaller, 'unknown')).toBe(false);
  });

  it('gives the download figures of a profile from the hardware result', () => {
    const withSizes = {
      ...result,
      downloads: { 'cpu-16gb': { download_bytes: 23_800_000_000, disk_bytes: 29_750_000_000 } },
      download_mbit_s: 100,
    } as SetupHardwareResult;

    expect(downloadFigures(withSizes, 'cpu-16gb', 'en')).toEqual({
      download: '23.8 GB',
      disk: '29.8 GB',
      minutes: 32,
      speed: 100,
    });
    expect(downloadFigures(withSizes, 'cpu-16gb', 'nl')?.download).toBe('23,8 GB');
    expect(downloadFigures(withSizes, 'gpu-24gb', 'en')).toBeNull();
    expect(downloadFigures(result, 'cpu-16gb', 'en')).toBeNull();
    expect(downloadFigures(withSizes, null, 'en')).toBeNull();
    const empty = { download_bytes: 0, disk_bytes: 0 };
    const odd = { download_bytes: Number.NaN, disk_bytes: 1 };
    expect(downloadFigures({ ...withSizes, downloads: { x: empty } }, 'x', 'en')).toBeNull();
    expect(downloadFigures({ ...withSizes, downloads: { x: odd } }, 'x', 'en')).toBeNull();
  });

  it('reads the result of a succeeded hardware job only', () => {
    const job = {
      id: 'j1',
      kind: 'hardware' as const,
      state: 'succeeded' as const,
      progress: null,
      result,
      error: null,
      startedAt: null,
      endedAt: null,
    };
    expect(hardwareResult(job)).toBe(result);
    expect(hardwareResult({ ...job, state: 'running' })).toBeNull();
    expect(hardwareResult({ ...job, kind: 'download-models' })).toBeNull();
    expect(hardwareResult({ ...job, result: { profile: 'x', recorded: true } })).toBeNull();
  });

  it('reads the folder warnings, strings only', () => {
    const job = {
      id: 'j2',
      kind: 'filesystem-root' as const,
      state: 'succeeded' as const,
      progress: null,
      result: { config: 'c', root: 'r', warnings: ['on a network share', 7] as string[] },
      error: null,
      startedAt: null,
      endedAt: null,
    };
    expect(folderWarnings(job)).toEqual([
      { key: 'setup.job.errorText', params: { text: 'on a network share' } },
    ]);
    expect(folderWarnings(null)).toEqual([]);
  });

  it('reads the folder warnings by their codes where the page knows them (#261)', () => {
    const job: SetupJob = {
      id: 'j3',
      kind: 'filesystem-root' as const,
      state: 'succeeded' as const,
      progress: null,
      result: {
        config: 'c',
        root: 'r',
        warnings: ['//nas.example.test/docs is on a network share', 'newer'],
        warning_details: [
          {
            code: 'folder_on_share',
            params: { path: '//nas.example.test/docs' },
            text: '//nas.example.test/docs is on a network share',
          },
          { code: 'from_a_newer_server', params: {}, text: 'newer' },
        ],
      },
      error: null,
      startedAt: null,
      endedAt: null,
    };
    expect(folderWarnings(job, 'nl')).toEqual([
      {
        key: 'setup.steps.folder.warnings.folder_on_share',
        params: { path: '//nas.example.test/docs' },
      },
      { key: 'setup.job.errorText', params: { text: 'newer' } },
    ]);
  });
});

describe('the answer language (#431)', () => {
  function settings(
    language: 'en' | 'nl',
    over: Partial<Pick<AppSettingsResponse, 'overridden' | 'locked'>> = {},
  ): AppSettingsResponse {
    return {
      settings: {
        branding: {
          productName: 'Polder AI',
          colors: {
            light: { accent: '#1d4ed8', secondary: '#0f766e' },
            dark: { accent: '#93c5fd', secondary: '#5eead4' },
          },
          mascot: true,
        },
        assistant: { name: 'Berta', gender: 'female' },
        language,
        projects: { maxFileSizeMb: 25 },
        feedback: { enabled: false },
      },
      overridden: [],
      locked: false,
      ...over,
    };
  }

  it('proposes the page language while polder.yaml has the shipped en', () => {
    expect(proposedAnswerLanguage(settings('en'), 'nl')).toBe('nl');
    expect(proposedAnswerLanguage(settings('en'), 'en')).toBe('en');
  });

  it('keeps a saved language, also when the page shows another one', () => {
    const saved = settings('en', { overridden: ['language'] });
    expect(proposedAnswerLanguage(saved, 'nl')).toBe('en');
    expect(proposedAnswerLanguage(settings('nl', { overridden: ['language'] }), 'en')).toBe('nl');
  });

  it('keeps another language than en from polder.yaml', () => {
    expect(proposedAnswerLanguage(settings('nl'), 'en')).toBe('nl');
  });

  it('proposes the language that applies while the settings are locked', () => {
    expect(proposedAnswerLanguage(settings('en', { locked: true }), 'nl')).toBe('en');
  });

  it('falls back to the language that applies for a page language without answers', () => {
    expect(proposedAnswerLanguage(settings('en'), 'de')).toBe('en');
  });

  it('writes only a language that changes the one that applies, never while locked', () => {
    expect(answerLanguageUpdate(settings('en'), 'nl')).toEqual({ language: 'nl' });
    expect(answerLanguageUpdate(settings('nl', { overridden: ['language'] }), 'en')).toEqual({
      language: 'en',
    });
    expect(answerLanguageUpdate(settings('en'), 'en')).toBeNull();
    expect(answerLanguageUpdate(settings('nl', { overridden: ['language'] }), 'nl')).toBeNull();
    expect(answerLanguageUpdate(settings('en', { locked: true }), 'nl')).toBeNull();
  });
});

describe('pathProblem', () => {
  it.each([
    ['', 'setup.path.empty'],
    ['   ', 'setup.path.empty'],
    ['/docs\u0000', 'setup.path.control'],
    ['/docs\n', 'setup.path.control'],
    ['/' + 'a'.repeat(1024), 'setup.path.tooLong'],
  ])('refuses %j', (value, key) => {
    expect(pathProblem(value)).toBe(key);
  });

  it.each(['/Users/Shared/Documents', '\\\\nas\\docs'])('leaves %j to the gateway', (value) => {
    expect(pathProblem(value)).toBeNull();
  });
});

describe('pathReason', () => {
  it.each([
    ['must be a non-empty string', 'setup.path.empty'],
    ['must be at most 1024 characters', 'setup.path.tooLong'],
    ['must not contain control characters', 'setup.path.control'],
    ['must not start or end with white space', 'setup.path.whitespace'],
    ['must be an absolute path', 'setup.path.absolute'],
  ])('translates the gateway reason %j', (reason, key) => {
    expect(pathReason(reason)).toEqual({ key });
  });

  it.each(['', 'something new the gateway says', 'must be an absolute path, please'])(
    'falls back to the generic text for %j',
    (reason) => {
      expect(pathReason(reason)).toEqual({ key: 'setup.path.refused' });
    },
  );
});

describe('pastedPath', () => {
  it.each([
    ['"\\\\nas.example.test\\Documents"', '\\\\nas.example.test\\Documents'],
    ['"\\\\nas.example.test\\My Documents"\r\n', '\\\\nas.example.test\\My Documents'],
    ['/Users/Shared/Documents', '/Users/Shared/Documents'],
    ['\t/Users/Shared/Documents\n', '/Users/Shared/Documents'],
    ['/Users/Shared/Docs ', '/Users/Shared/Docs '],
    ['"/Users/Shared/Docs "', '/Users/Shared/Docs '],
    ['"/Users/example/Copy "of" docs"', '"/Users/example/Copy "of" docs"'],
    ['"\\\\nas.example.test\\docs', '"\\\\nas.example.test\\docs'],
    ['\\\\nas.example.test\\docs"', '\\\\nas.example.test\\docs"'],
    ['"', '"'],
    ['""', ''],
    ['', ''],
    ["'/Users/Shared/My Documents'", '/Users/Shared/My Documents'],
    ["'/Users/example/Sam's docs'\n", "/Users/example/Sam's docs"],
    ["'/Users/Shared/Documents", "'/Users/Shared/Documents"],
    ["/Users/Shared/Documents'", "/Users/Shared/Documents'"],
    ["'relative/folder'", "'relative/folder'"],
    ["'", "'"],
  ] as const)('turns %j into %j', (text, expected) => {
    expect(pastedPath(text)).toBe(expected);
  });
});

describe('model packs on this computer', () => {
  const pack = {
    path: '/Users/example/Downloads/polder-models-cpu-16gb.zip',
    size: 4_200_000_000,
    modified: '2026-11-20T09:30:00+01:00',
    profile: 'cpu-16gb',
  };
  const findJob = (over: Partial<SetupJob>): SetupJob => ({
    id: 'fp-1',
    kind: 'find-packs',
    state: 'succeeded',
    progress: null,
    result: { packs: [pack] },
    error: null,
    startedAt: null,
    endedAt: null,
    ...over,
  });

  it('reads the packs of a succeeded find-packs job only', () => {
    expect(foundPacks(findJob({}))).toEqual([pack]);
    expect(foundPacks(findJob({ result: null }))).toEqual([]);
    expect(foundPacks(findJob({ state: 'running', result: null }))).toBeNull();
    expect(foundPacks(findJob({ state: 'failed', result: null }))).toBeNull();
    expect(foundPacks(findJob({ kind: 'import-pack' }))).toBeNull();
    expect(foundPacks(null)).toBeNull();
  });

  it.each([
    [400, 'invalid', 'unsupported'],
    [404, null, 'unsupported'],
    [401, null, 'session'],
    [403, null, 'session'],
    [409, 'busy', 'failed'],
    [400, 'network_not_confirmed', 'failed'],
    [404, 'job_not_found', 'failed'],
    [503, 'unavailable', 'failed'],
    [0, null, 'failed'],
  ])('reads a refused search (%i %s) as %s', (status, code, expected) => {
    expect(packSearchFailure(status, code)).toBe(expected);
  });

  // Windows paths on purpose: the wizard splits the paths run-all finds on a Windows computer.
  const winPack = 'C:\\Users\\example\\Downloads\\polder-models.zip'; // hygiene: allow
  const winFolder = 'C:\\Users\\example\\Downloads'; // hygiene: allow
  const winRootPack = 'D:\\polder-models.zip'; // hygiene: allow
  const winRoot = 'D:\\'; // hygiene: allow

  it.each([
    ['/Users/example/Downloads/polder-models.zip', 'polder-models.zip', '/Users/example/Downloads'],
    [winPack, 'polder-models.zip', winFolder],
    ['/polder-models.zip', 'polder-models.zip', '/'],
    [winRootPack, 'polder-models.zip', winRoot],
    ['polder-models.zip', 'polder-models.zip', ''],
  ])('splits %s into its name and folder', (path, name, folder) => {
    expect(splitPath(path)).toEqual({ name, folder });
  });

  it('writes the size in GB and the date in the language', () => {
    expect(formatGigabytes(4_200_000_000, 'en')).toBe('4.2 GB');
    expect(formatGigabytes(4_200_000_000, 'nl')).toBe('4,2 GB');
    expect(formatGigabytes(350_000_000, 'en')).toBe('0.4 GB');
    expect(formatDateTime('2026-11-20T09:30:00+01:00', 'en')).toMatch(/2026/);
    expect(formatDateTime('not a date', 'en')).toBe('not a date');
  });
});

describe('progress numbers', () => {
  it('writes bytes in decimal units, in the language', () => {
    expect(formatBytes(512, 'en')).toBe('512 B');
    expect(formatBytes(1_500_000, 'en')).toBe('1.5 MB');
    expect(formatBytes(1_500_000, 'nl')).toBe('1,5 MB');
    expect(formatBytes(4_700_000_000, 'en')).toBe('4.7 GB');
    expect(formatBytes(47_000_000_000, 'en')).toBe('47 GB');
  });

  it('writes durations as m:ss or h:mm:ss', () => {
    expect(formatDuration(5)).toBe('0:05');
    expect(formatDuration(200)).toBe('3:20');
    expect(formatDuration(3_900)).toBe('1:05:00');
  });

  it('gives a percentage only with a known total', () => {
    expect(percentDone(50, 200)).toBe(25);
    expect(percentDone(50, null)).toBeNull();
    expect(percentDone(null, 200)).toBeNull();
    expect(percentDone(300, 200)).toBe(100);
  });
});

describe('the followed job id', () => {
  afterEach(() => localStorage.removeItem(SETUP_JOB_STORAGE_KEY));

  it('is kept and forgotten', () => {
    storeJobId('job-1');
    expect(readJobId()).toBe('job-1');
    storeJobId(null);
    expect(readJobId()).toBeNull();
  });

  it('ignores anything that is not a job id', () => {
    localStorage.setItem(SETUP_JOB_STORAGE_KEY, '../status');
    expect(SETUP_JOB_ID_PATTERN.test('../status')).toBe(false);
    expect(readJobId()).toBeNull();
  });
});

describe('pollFailure', () => {
  it.each<[number, string]>([
    [401, 'session'],
    [403, 'session'],
    [400, 'refused'],
    [429, 'backoff'],
    [500, 'backoff'],
    [502, 'backoff'],
    [503, 'backoff'],
    [504, 'backoff'],
    [0, 'retry'],
    [409, 'retry'],
  ])('HTTP %i → %s', (status, expected) => {
    expect(pollFailure(status)).toBe(expected);
  });
});

describe('polling intervals', () => {
  it('polls the status every 2–3 s and a running job every 1–2 s', () => {
    expect(STATUS_POLL_MS).toBeGreaterThanOrEqual(2_000);
    expect(STATUS_POLL_MS).toBeLessThanOrEqual(3_000);
    expect(JOB_POLL_MS).toBeGreaterThanOrEqual(1_000);
    expect(JOB_POLL_MS).toBeLessThanOrEqual(2_000);
  });

  it('stays below the gateway limit of 120 polls a minute, both together', () => {
    expect(60_000 / STATUS_POLL_MS + 60_000 / JOB_POLL_MS).toBeLessThan(120);
  });
});

describe('Poller', () => {
  /** Timers that run only when the spec says so. */
  function manualTimers() {
    const pending = new Map<number, { fn: () => void; ms: number }>();
    let next = 1;
    const timers: PollTimers = {
      set: (fn, ms) => {
        const id = next++;
        pending.set(id, { fn, ms });
        return id;
      },
      clear: (id) => {
        pending.delete(id as number);
      },
    };
    return {
      timers,
      pending,
      fire(): void {
        const [id, entry] = [...pending.entries()][0]!;
        pending.delete(id);
        entry.fn();
      },
    };
  }

  const flush = () => new Promise<void>((resolve) => setTimeout(resolve));

  it('runs at once, then once per interval after each run ended', async () => {
    const t = manualTimers();
    let runs = 0;
    const poller = new Poller(async () => (++runs, true), 1_500, t.timers);

    poller.start();
    await flush();
    expect(runs).toBe(1);
    expect([...t.pending.values()].map((p) => p.ms)).toEqual([1_500]);

    t.fire();
    await flush();
    expect(runs).toBe(2);
    expect(t.pending.size).toBe(1);
    expect(poller.running).toBe(true);
  });

  it('stops when the task says so', async () => {
    const t = manualTimers();
    let runs = 0;
    const poller = new Poller(async () => ++runs < 2, 1_000, t.timers);

    poller.start();
    await flush();
    t.fire();
    await flush();

    expect(runs).toBe(2);
    expect(t.pending.size).toBe(0);
    expect(poller.running).toBe(false);
  });

  it('schedules nothing after stop(), not even from a run still under way', async () => {
    const t = manualTimers();
    let release!: (again: boolean) => void;
    const poller = new Poller(
      () => new Promise<boolean>((resolve) => (release = resolve)),
      1_000,
      t.timers,
    );

    poller.start();
    poller.stop();
    release(true);
    await flush();

    expect(t.pending.size).toBe(0);
    expect(poller.running).toBe(false);
  });

  it('tries again after a task that throws', async () => {
    const t = manualTimers();
    const poller = new Poller(
      async () => {
        throw new Error('offline');
      },
      2_500,
      t.timers,
    );

    poller.start();
    await flush();

    expect(t.pending.size).toBe(1);
    poller.stop();
    expect(t.pending.size).toBe(0);
  });

  it('runs at once again on start() and replaces the scheduled poll', async () => {
    const t = manualTimers();
    let runs = 0;
    const poller = new Poller(async () => (++runs, true), 2_500, t.timers);

    poller.start();
    await flush();
    poller.start();
    await flush();

    expect(runs).toBe(2);
    expect(t.pending.size).toBe(1);
  });

  it('doubles the wait on backoff up to the cap, and returns to the interval after a success', async () => {
    const t = manualTimers();
    const answers: PollResult[] = ['backoff', 'backoff', 'backoff', 'backoff', true];
    const poller = new Poller(async () => answers.shift() ?? true, 2_500, t.timers, 15_000);
    const waits: number[] = [];

    poller.start();
    for (let i = 0; i < 5; i++) {
      await flush();
      waits.push([...t.pending.values()][0]!.ms);
      t.fire();
    }

    expect(waits).toEqual([5_000, 10_000, 15_000, 15_000, 2_500]);
    poller.stop();
  });

  it('backs off to 30 s at most by default', async () => {
    const t = manualTimers();
    const poller = new Poller(async () => 'backoff' as const, 1_500, t.timers);

    poller.start();
    for (let i = 0; i < 8; i++) {
      await flush();
      t.fire();
    }
    await flush();

    expect(poller.delay).toBe(MAX_POLL_BACKOFF_MS);
    expect(MAX_POLL_BACKOFF_MS).toBe(30_000);
    poller.stop();
  });

  it('never runs two requests at once: a start() during a run waits for it, answers in order', async () => {
    const t = manualTimers();
    const pending: ((value: string) => void)[] = [];
    let inFlight = 0;
    let most = 0;
    const written: string[] = [];
    const poller = new Poller(
      async () => {
        inFlight++;
        most = Math.max(most, inFlight);
        const value = await new Promise<string>((resolve) => pending.push(resolve));
        inFlight--;
        written.push(value);
        return true;
      },
      2_500,
      t.timers,
    );

    poller.start(); // the older request
    await flush();
    poller.start(); // asked while the older one is still under way
    await flush();
    expect(pending).toHaveLength(1);

    pending[0]!('older');
    await flush();
    expect(pending).toHaveLength(2);
    pending[1]!('newer');
    await flush();

    expect(written).toEqual(['older', 'newer']);
    expect(most).toBe(1);
    expect(t.pending.size).toBe(1);
    poller.stop();
  });

  it('starts again after a stop() and start() during a run', async () => {
    const t = manualTimers();
    let release!: () => void;
    let runs = 0;
    const poller = new Poller(
      () =>
        new Promise<boolean>((resolve) => {
          runs++;
          release = () => resolve(true);
        }),
      1_000,
      t.timers,
    );

    poller.start();
    await flush();
    poller.stop();
    poller.start();
    release();
    await flush();

    expect(runs).toBe(2);
    expect(poller.running).toBe(true);
    poller.stop();
  });

  it('uses real timers by default, with the interval it was given', async () => {
    vi.useFakeTimers();
    try {
      let runs = 0;
      const poller = new Poller(async () => (++runs, true), STATUS_POLL_MS);
      poller.start();
      await vi.advanceTimersByTimeAsync(0);
      expect(runs).toBe(1);
      await vi.advanceTimersByTimeAsync(STATUS_POLL_MS - 1);
      expect(runs).toBe(1);
      await vi.advanceTimersByTimeAsync(1);
      expect(runs).toBe(2);
      poller.stop();
      await vi.advanceTimersByTimeAsync(STATUS_POLL_MS * 3);
      expect(runs).toBe(2);
    } finally {
      vi.useRealTimers();
    }
  });
});
