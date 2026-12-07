/**
 * Spec for `IndexingPageComponent` (Administration → Indexing): the page title and intro, and the
 * index status component with no way to start a run. The status service is a stub that answers
 * once.
 */

import { provideZonelessChangeDetection } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import type { IndexStatusResponse } from '@polder-ai/shared-types';

import { IndexStatusService } from '../../services/index-status.service';
import { IndexingPageComponent } from './indexing.component';

const ANSWER: IndexStatusResponse = {
  agent: 'ok',
  status: {
    phase: null,
    filesDone: null,
    filesTotal: null,
    failed: 0,
    roots: [{ key: 'documents', path: '/srv/example/docs' }],
    lastRun: {
      id: 'run-1',
      state: 'finished',
      startedAt: '2026-12-07T09:00:00Z',
      endedAt: '2026-12-07T09:05:00Z',
      error: null,
      filesFailed: 0,
    },
  },
};

describe('IndexingPageComponent', () => {
  let fixture: ComponentFixture<IndexingPageComponent>;

  beforeEach(async () => {
    TestBed.configureTestingModule({
      providers: [
        provideZonelessChangeDetection(),
        { provide: IndexStatusService, useValue: { status: () => Promise.resolve(ANSWER) } },
      ],
    });
    fixture = TestBed.createComponent(IndexingPageComponent);
    fixture.detectChanges();
    await fixture.whenStable();
    fixture.detectChanges();
  });

  afterEach(() => fixture.destroy());

  it('has the Indexing heading and shows the status with the covered folder', () => {
    const el = fixture.nativeElement as HTMLElement;
    expect(el.querySelector('h1')?.textContent?.trim()).toBe('Indexing');
    expect(el.querySelector('[data-testid="index-state"]')?.textContent).toContain('Finished at');
    expect(el.querySelector('[data-testid="index-roots"] code')?.textContent).toBe(
      '/srv/example/docs',
    );
  });

  it('has no button to start indexing', () => {
    expect((fixture.nativeElement as HTMLElement).querySelector('button')).toBeNull();
  });
});
