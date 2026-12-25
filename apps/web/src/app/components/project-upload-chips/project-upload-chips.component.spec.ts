/**
 * Spec for `pl-project-upload-chips`: the words of every phase (never colour
 * alone), the progress bar only while the share is known, failures and the
 * replace-or-keep question as alerts, Try again only when sending again can
 * help, the project page's texts for the name conflict, and the events the
 * buttons emit. English texts.
 */

import { provideZonelessChangeDetection } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';

import { i18nText } from '../../i18n/i18n-text';
import type { ChatUpload } from '../../services/chat-project-uploads.service';
import { type ConflictChoice, ProjectUploadChipsComponent } from './project-upload-chips.component';

function upload(over: Partial<ChatUpload> = {}): ChatUpload {
  return {
    key: 1,
    name: 'Contract.pdf',
    file: new File(['x'], 'Contract.pdf'),
    projectId: 'p-1',
    projectName: 'Contracts',
    phase: 'uploading',
    percent: 45,
    reason: null,
    retryable: true,
    conflictIds: [],
    duplicate: false,
    notReplaced: 0,
    ...over,
  };
}

describe('ProjectUploadChipsComponent', () => {
  let fixture: ComponentFixture<ProjectUploadChipsComponent>;
  let root: HTMLElement;
  let retried: number[];
  let removed: number[];
  let resolved: ConflictChoice[];

  async function show(uploads: ChatUpload[], refreshFailed = false): Promise<void> {
    TestBed.configureTestingModule({ providers: [provideZonelessChangeDetection()] });
    fixture = TestBed.createComponent(ProjectUploadChipsComponent);
    fixture.componentRef.setInput('uploads', uploads);
    fixture.componentRef.setInput('refreshFailed', refreshFailed);
    retried = [];
    removed = [];
    resolved = [];
    fixture.componentInstance.retry.subscribe((k) => retried.push(k));
    fixture.componentInstance.remove.subscribe((k) => removed.push(k));
    fixture.componentInstance.resolve.subscribe((c) => resolved.push(c));
    root = fixture.nativeElement as HTMLElement;
    fixture.detectChanges();
    await fixture.whenStable();
  }

  function update(uploads: ChatUpload[], refreshFailed = false): void {
    fixture.componentRef.setInput('uploads', uploads);
    fixture.componentRef.setInput('refreshFailed', refreshFailed);
    fixture.detectChanges();
  }

  function q<T extends HTMLElement>(testId: string): T | null {
    return root.querySelector<T>(`[data-testid="${testId}"]`);
  }

  function state(): string {
    return q('project-upload-state')?.textContent?.replace(/\s+/g, ' ').trim() ?? '';
  }

  afterEach(() => fixture.destroy());

  it('shared documents (ADR 0020): waiting for the index run, then the run counters', async () => {
    const shared = { shared: true, projectId: '', projectName: '', percent: null };
    await show([upload({ ...shared, phase: 'waiting' })]);
    expect(state()).toBe('Waiting for the next index run');
    update([upload({ ...shared, phase: 'indexing', run: { done: 3, total: 10 } })]);
    expect(state()).toBe('Indexing… 3 of 10 files');
    update([upload({ ...shared, phase: 'indexing', run: null })]);
    expect(state()).toBe('Indexing…');
    update([upload({ ...shared, phase: 'ready' })]);
    expect(state()).toBe('✓ Ready to ask');
    update([upload({ ...shared, phase: 'waiting' })], true);
    expect(q('project-upload-refresh-failed')).not.toBeNull();
  });

  it('renders nothing without uploads', async () => {
    await show([]);
    expect(q('project-upload-chips')).toBeNull();
  });

  it('says "Uploading 45%" with a progress bar that screen readers skip', async () => {
    await show([upload()]);
    expect(state()).toBe('Uploading 45%');
    const bar = root.querySelector('progress')!;
    expect(bar.value).toBe(45);
    expect(bar.getAttribute('aria-hidden')).toBe('true');
    expect(root.querySelector('[role="alert"]')).toBeNull();
  });

  it('has no bar and no number while the share sent is unknown', async () => {
    await show([upload({ percent: null })]);
    expect(state()).toBe('Uploading…');
    expect(root.querySelector('progress')).toBeNull();
  });

  it.each([
    ['reading', 'Reading…'],
    ['indexing', 'Indexing…'],
  ] as const)('says %s', async (phase, text) => {
    await show([upload({ phase, percent: null })]);
    expect(state()).toBe(text);
  });

  it('says the file is ready to ask about, with a check that is not read out', async () => {
    await show([upload({ phase: 'ready', percent: null })]);
    expect(state()).toContain('Ready to ask');
    expect(q('project-upload-state')!.querySelector('[aria-hidden="true"]')?.textContent).toBe('✓');
  });

  it('says a duplicate is already in the project', async () => {
    await show([upload({ phase: 'ready', percent: null, duplicate: true })]);
    expect(state()).toContain('Already in this project');
    expect(state()).not.toContain('Ready to ask');
  });

  it('says a duplicate in the inbox is already in the inbox, not in a project (#404)', async () => {
    await show([upload({ phase: 'ready', percent: null, duplicate: true, inbox: true })]);
    expect(state()).toContain('Already in your inbox');
  });

  it('shows a failure as an alert with the reason, Try again and Remove', async () => {
    await show([upload({ phase: 'failed', percent: null, reason: i18nText('errors.unknown') })]);
    const alert = q('project-upload-failed')!;
    expect(alert.getAttribute('role')).toBe('alert');
    expect(alert.textContent).toMatch(/^Failed: .+/);
    q<HTMLButtonElement>('project-upload-retry')!.click();
    q<HTMLButtonElement>('project-upload-remove')!.click();
    expect(retried).toEqual([1]);
    expect(removed).toEqual([1]);
  });

  it('offers no Try again when sending the file again cannot help', async () => {
    await show([
      upload({
        phase: 'failed',
        percent: null,
        retryable: false,
        reason: i18nText('projects.detail.upload.empty'),
      }),
    ]);
    expect(q('project-upload-failed')!.textContent).toContain('Failed: The file is empty.');
    expect(q('project-upload-retry')).toBeNull();
    expect(q('project-upload-remove')).not.toBeNull();
  });

  it('asks replace or keep both for a taken name, with the project page texts', async () => {
    await show([upload({ phase: 'conflict', percent: null, conflictIds: ['d-1'] })]);
    const question = q('project-upload-conflict')!;
    expect(question.getAttribute('role')).toBe('alert');
    expect(question.textContent).toContain('already has a document named Contract.pdf');
    expect(q('project-upload-replace')!.textContent?.trim()).toBe('Replace');
    expect(q('project-upload-keep')!.textContent?.trim()).toBe('Keep both');
    q<HTMLButtonElement>('project-upload-replace')!.click();
    q<HTMLButtonElement>('project-upload-keep')!.click();
    expect(resolved).toEqual([
      { key: 1, choice: 'replace' },
      { key: 1, choice: 'keep' },
    ]);
    expect(q('project-upload-remove')!.getAttribute('aria-label')).toBe('Do not add Contract.pdf');
  });

  it('counts the documents of a conflict with several', async () => {
    await show([upload({ phase: 'conflict', percent: null, conflictIds: ['d-1', 'd-2'] })]);
    expect(q('project-upload-conflict')!.textContent).toContain('2 documents named Contract.pdf');
    expect(q('project-upload-keep')!.textContent?.trim()).toBe('Keep all');
  });

  it('warns, as an alert, about old documents a replace could not remove', async () => {
    await show([upload({ phase: 'reading', percent: null, notReplaced: 1 })]);
    // Only a finished file carries the notice; a file still being read shows its phase.
    expect(q('project-upload-not-replaced')).toBeNull();
    update([upload({ phase: 'ready', percent: null, notReplaced: 2 })]);
    const note = q('project-upload-not-replaced')!;
    expect(note.getAttribute('role')).toBe('alert');
    expect(note.textContent).toContain('2 older documents');
    // The chat has no document list: the text names the project instead.
    expect(note.textContent).toContain('still in project Contracts');
    expect(note.textContent).not.toContain('in the list');
    update([upload({ phase: 'ready', percent: null, notReplaced: 1 })]);
    expect(q('project-upload-not-replaced')!.textContent).toContain('still in project Contracts');
  });

  it('mentions a failed status refresh only while the file waits to be processed', async () => {
    await show([upload({ phase: 'indexing', percent: null })], true);
    expect(q('project-upload-refresh-failed')).not.toBeNull();
    update([upload({ phase: 'ready', percent: null })], true);
    expect(q('project-upload-refresh-failed')).toBeNull();
  });

  it('names the file in the Remove button', async () => {
    await show([upload({ phase: 'ready', percent: null })]);
    expect(q('project-upload-remove')!.getAttribute('aria-label')).toBe(
      'Remove Contract.pdf from this list',
    );
  });

  it('labels the button of an upload being sent as a cancel, not a removal', async () => {
    await show([upload()]);
    expect(q('project-upload-remove')!.getAttribute('aria-label')).toBe('Do not add Contract.pdf');
  });

  it('is not a live region: the page announces the milestones', async () => {
    await show([upload({ phase: 'indexing', percent: null })]);
    expect(root.querySelector('[aria-live], [role="status"]')).toBeNull();
  });
});
