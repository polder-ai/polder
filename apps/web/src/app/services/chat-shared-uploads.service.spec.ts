/**
 * Spec for the composer's uploads into the shared documents folder
 * (ChatSharedUploads, ADR 0020): offered only for `autoTarget`
 * `documents-folder`; the chip's walk from "uploading" through "waiting for
 * the next index run" and "indexing" with the run's counters to "ready"
 * (status polled with fake timers); a failed file, a refused upload that
 * cannot be retried and a network failure that can; the one-time
 * confirmation remembered in local storage per user and folder; the folder
 * read from the index status; and polling that stops with the page.
 */

import { HttpEventType, provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { type WritableSignal, provideZonelessChangeDetection, signal } from '@angular/core';
import { TestBed } from '@angular/core/testing';
import type { CapabilitiesResponse, Upload } from '@polder-ai/shared-types';

import { environment } from '../../environments/environment';
import { CapabilitiesService } from './capabilities.service';
import {
  ChatSharedUploads,
  SHARED_UPLOAD_CONFIRMED_KEY_PREFIX,
  folderDigest,
  sharedUploadConfirmedKey,
} from './chat-shared-uploads.service';
import { CURRENT_USER_ID } from './identity.service';
import { IndexStatusService } from './index-status.service';
import { PROJECT_POLL_INTERVAL_MS } from './project-polling.service';

const BASE = `${environment.apiBaseUrl}/api/uploads`;
const ID = '3f2b1c4e-5d6a-4b7c-8d9e-0a1b2c3d4e5f';
const INTERVAL = 500;
const FILE = new File(['hello world'], 'Contract.pdf');
const ACCEPTED = { status: 202, statusText: 'Accepted' };
const FOLDER = '/srv/docs/Polder uploads';
const USER = 'uid-admin-a';

function clearConfirmations(): void {
  for (let i = localStorage.length - 1; i >= 0; i--) {
    const key = localStorage.key(i);
    if (key?.startsWith(SHARED_UPLOAD_CONFIRMED_KEY_PREFIX)) {
      localStorage.removeItem(key);
    }
  }
}

const ADMIN_CAPS: CapabilitiesResponse = {
  projects: { available: true, maxFileSizeMb: 1, allowedExtensions: ['pdf', 'txt'] },
  uploads: { autoTarget: 'documents-folder' },
};

function upload(over: Partial<Upload> = {}): Upload {
  return {
    id: ID,
    target: 'documents-folder',
    name: 'Contract.pdf',
    extension: 'pdf',
    sizeBytes: 11,
    createdAt: 1,
    status: 'waiting',
    errorCode: null,
    storedName: 'Contract (2).pdf',
    ...over,
  };
}

describe('ChatSharedUploads', () => {
  let store: ChatSharedUploads;
  let http: HttpTestingController;
  let indexStatus: { status: ReturnType<typeof vi.fn> };
  let userId: WritableSignal<string | null>;

  async function setup(caps: CapabilitiesResponse = ADMIN_CAPS): Promise<void> {
    vi.useFakeTimers();
    indexStatus = {
      status: vi.fn().mockResolvedValue({
        agent: 'ok',
        status: { uploadsFolder: FOLDER },
      }),
    };
    userId = signal<string | null>(USER);
    TestBed.configureTestingModule({
      providers: [
        provideZonelessChangeDetection(),
        provideHttpClient(),
        provideHttpClientTesting(),
        ChatSharedUploads,
        { provide: PROJECT_POLL_INTERVAL_MS, useValue: INTERVAL },
        { provide: IndexStatusService, useValue: indexStatus },
        { provide: CapabilitiesService, useValue: { capabilities: signal(caps).asReadonly() } },
        { provide: CURRENT_USER_ID, useValue: userId },
      ],
    });
    http = TestBed.inject(HttpTestingController);
    store = TestBed.inject(ChatSharedUploads);
    // The folder is read as soon as the upload is offered.
    TestBed.tick();
    await vi.advanceTimersByTimeAsync(0);
  }

  async function nextPoll(answer: Upload, index: unknown = null): Promise<void> {
    await vi.advanceTimersByTimeAsync(INTERVAL);
    http.expectOne(`${BASE}/${ID}`).flush({ upload: answer, index });
    await vi.advanceTimersByTimeAsync(0);
  }

  function chip() {
    const [first] = store.uploads();
    if (!first) {
      throw new Error('no chip');
    }
    return first;
  }

  beforeEach(() => clearConfirmations());

  afterEach(() => {
    http.verify();
    vi.useRealTimers();
    clearConfirmations();
  });

  it('is offered only for the documents-folder target', async () => {
    await setup({ ...ADMIN_CAPS, uploads: { autoTarget: null } });
    expect(store.offered()).toBe(false);
    store.add(FILE);
    http.expectNone(BASE);
    expect(store.uploads()).toEqual([]);
  });

  it('walks uploading -> waiting -> indexing with counters -> ready, announcing the milestones', async () => {
    await setup();
    expect(store.offered()).toBe(true);
    expect(store.accept()).toBe('.pdf,.txt');
    store.add(FILE);
    expect(chip()).toMatchObject({ phase: 'uploading', percent: 0, shared: true });
    expect(store.announcement()).toBe('Adding Contract.pdf to the shared documents.');

    const req = http.expectOne(BASE);
    expect(req.request.method).toBe('POST');
    req.event({ type: HttpEventType.UploadProgress, loaded: 30, total: 100 });
    expect(chip().percent).toBe(30);
    req.flush({ upload: upload() }, ACCEPTED);
    await vi.advanceTimersByTimeAsync(0);
    expect(chip().phase).toBe('waiting');

    await nextPoll(upload());
    expect(chip().phase).toBe('waiting');
    await nextPoll(upload({ status: 'indexing' }), {
      phase: 'parse',
      filesDone: 3,
      filesTotal: 10,
    });
    expect(chip()).toMatchObject({ phase: 'indexing', run: { done: 3, total: 10 } });
    await nextPoll(upload({ status: 'indexing' }), {
      phase: 'embed',
      filesDone: null,
      filesTotal: null,
    });
    expect(chip()).toMatchObject({ phase: 'indexing', run: null });
    await nextPoll(upload({ status: 'ready' }));
    expect(chip().phase).toBe('ready');
    expect(store.announcement()).toBe(
      'Contract.pdf is in the shared documents and ready to ask about.',
    );

    await vi.advanceTimersByTimeAsync(INTERVAL * 3);
    http.expectNone(`${BASE}/${ID}`);
  });

  it('shows a failed file with its reason, without Try again', async () => {
    await setup();
    store.add(FILE);
    http.expectOne(BASE).flush({ upload: upload() }, ACCEPTED);
    await vi.advanceTimersByTimeAsync(0);
    await nextPoll(upload({ status: 'failed', errorCode: 'no_text' }));
    expect(chip()).toMatchObject({ phase: 'failed', retryable: false });
    expect(chip().reason?.key).toBe('projects.document.error.no_text');
  });

  it('a refusal cannot be retried, a network failure can', async () => {
    await setup();
    store.add(FILE);
    http
      .expectOne(BASE)
      .flush(
        { statusCode: 403, code: 'upload_target_forbidden', message: 'x' },
        { status: 403, statusText: 'Forbidden' },
      );
    expect(chip()).toMatchObject({ phase: 'failed', retryable: false });
    expect(chip().reason?.key).toBe('errors.api.upload_target_forbidden');
    store.retry(chip().key);
    http.expectNone(BASE);

    store.remove(chip().key);
    store.add(FILE);
    http.expectOne(BASE).error(new ProgressEvent('error'));
    expect(chip()).toMatchObject({ phase: 'failed', retryable: true });
    store.retry(chip().key);
    http.expectOne(BASE).flush({ upload: upload() }, ACCEPTED);
    await vi.advanceTimersByTimeAsync(0);
    expect(chip().phase).toBe('waiting');
    store.remove(chip().key);
  });

  it('refuses a file of a type projects do not take, without a call', async () => {
    await setup();
    store.add(new File(['x'], 'tool.exe'));
    http.expectNone(BASE);
    expect(chip()).toMatchObject({ phase: 'failed', retryable: false });
  });

  it('remembers the one-time confirmation in this browser, for this user and folder', async () => {
    await setup();
    expect(indexStatus.status).toHaveBeenCalledTimes(1); // read before any click
    expect(store.confirmed()).toBe(false);
    store.confirm();
    expect(store.confirmed()).toBe(true);
    expect(localStorage.getItem(sharedUploadConfirmedKey(USER, FOLDER))).toBe('1');
    // The key names the folder by a digest only: the browser's storage never holds the path.
    const stored = Array.from({ length: localStorage.length }, (_, i) => localStorage.key(i) ?? '');
    expect(stored.filter((key) => key.startsWith(SHARED_UPLOAD_CONFIRMED_KEY_PREFIX))).toEqual([
      `${SHARED_UPLOAD_CONFIRMED_KEY_PREFIX}:${USER}:${folderDigest(FOLDER)}`,
    ]);
    expect(stored.some((key) => key.includes('srv') || key.includes('Polder%20uploads'))).toBe(
      false,
    );

    // A new page in this browser knows it as soon as the folder is read.
    TestBed.resetTestingModule();
    await setup();
    expect(store.confirmed()).toBe(true);
  });

  it('names a folder by the FNV-1a digest of its UTF-8 path', () => {
    // Published FNV-1a 32-bit test vectors.
    expect(folderDigest('')).toBe('811c9dc5');
    expect(folderDigest('a')).toBe('e40c292c');
    expect(folderDigest('foobar')).toBe('bf9cf968');
    expect(folderDigest('/srv/docs/Polder uploads')).toMatch(/^[0-9a-f]{8}$/);
    expect(folderDigest('/srv/docs/Überweisungen')).not.toBe(
      folderDigest('/srv/docs/Uberweisungen'),
    );
  });

  it('asks another administrator in this browser again', async () => {
    await setup();
    store.confirm();
    userId.set('uid-admin-b');
    expect(store.confirmed()).toBe(false);
    userId.set(USER);
    expect(store.confirmed()).toBe(true);
  });

  it('asks again when the folder changed', async () => {
    await setup();
    store.confirm();
    indexStatus.status.mockResolvedValueOnce({
      agent: 'ok',
      status: { uploadsFolder: '/srv/other/Polder uploads' },
    });
    expect(await store.folder()).toEqual({ path: '/srv/other/Polder uploads' });
    expect(store.confirmed()).toBe(false);
    store.confirm();
    expect(store.confirmed()).toBe(true);
    expect(localStorage.getItem(sharedUploadConfirmedKey(USER, FOLDER))).toBe('1');
    expect(localStorage.getItem(sharedUploadConfirmedKey(USER, '/srv/other/Polder uploads'))).toBe(
      '1',
    );
  });

  it('remembers nothing while the folder or the user is unknown', async () => {
    await setup();
    indexStatus.status.mockRejectedValueOnce(new Error('403'));
    expect(await store.folder()).toBeNull();
    store.confirm();
    expect(store.confirmed()).toBe(false);

    expect(await store.folder()).toEqual({ path: FOLDER });
    userId.set(null);
    store.confirm();
    expect(store.confirmed()).toBe(false);
    const stored = Array.from({ length: localStorage.length }, (_, i) => localStorage.key(i));
    expect(stored.filter((key) => key?.startsWith(SHARED_UPLOAD_CONFIRMED_KEY_PREFIX))).toEqual([]);
  });

  it('reads the folder for the confirmation from the index status', async () => {
    await setup();
    expect(await store.folder()).toEqual({ path: FOLDER });
    indexStatus.status.mockRejectedValueOnce(new Error('403'));
    expect(await store.folder()).toBeNull();
    indexStatus.status.mockResolvedValueOnce({ agent: 'unavailable', status: null });
    expect(await store.folder()).toBeNull();
  });

  it('stops polling when the page goes away', async () => {
    await setup();
    store.add(FILE);
    http.expectOne(BASE).flush({ upload: upload() }, ACCEPTED);
    await vi.advanceTimersByTimeAsync(0);
    TestBed.resetTestingModule();
    await vi.advanceTimersByTimeAsync(INTERVAL * 3);
    http.expectNone(`${BASE}/${ID}`);
  });
});
