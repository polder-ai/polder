/**
 * `SourcesListComponent` — the per-source rows.
 *
 * Every row renders fields the `entries` computed derives once per input
 * change (detail line, "Open" href, the visible thumbnails and the "+N"
 * overflow count), so the template makes no per-row calls on each change
 * detection pass.
 *
 * Only portable test APIs (no fake clocks or runner-specific spies), so the
 * file runs under Karma and Vitest alike.
 */

import { type ComponentFixture, TestBed } from '@angular/core/testing';
import type { Snippet, SnippetImage } from '@polder-ai/shared-types';

import { CATALOG_FILES } from '../../testing/i18n-testing';
import { LANG_STORAGE_KEY } from '../i18n/i18n.config';
import { LanguageService } from '../i18n/language.service';
import { SourcesListComponent } from './sources-list.component';

function image(n: number): SnippetImage {
  return { id: `img-${n}`, url: `/api/media/confluence/img-${n}`, fileName: `schema-${n}.png` };
}

const JIRA: Snippet = {
  id: 'jira-AINF-385-0',
  source: 'jira',
  title: 'AINF-385 Request a laptop',
  url: 'https://jira.example/browse/AINF-385',
  score: 0.8,
  text: 'Request a laptop.',
  metadata: { issue_key: 'AINF-385' },
};

const FILE: Snippet = {
  id: 'fs-2-19',
  source: 'filesystem',
  title: 'bap.pdf',
  url: 'file:///X:/share/plan.pdf',
  score: 0.7,
  text: 'Contents.',
  metadata: { path: 'X:\\share\\plan.pdf' }, // hygiene: allow
};

const CONFLUENCE: Snippet = {
  id: 'conf-1',
  source: 'confluence',
  title: 'Onboarding',
  url: 'https://confluence.example/pages/1',
  score: 0.9,
  text: 'Onboarding.',
  metadata: {},
  images: [1, 2, 3, 4, 5, 6].map(image),
};

describe('SourcesListComponent rows', () => {
  let fixture: ComponentFixture<SourcesListComponent>;
  let root: HTMLElement;

  function rowOf(title: string): HTMLElement {
    const row = Array.from(root.querySelectorAll<HTMLElement>('.source-rows > li')).find(
      (li) => li.querySelector('.source-title')?.textContent?.trim() === title,
    );
    if (!row) {
      throw new Error(`no row titled ${title}`);
    }
    return row;
  }

  beforeEach(() => {
    TestBed.configureTestingModule({ imports: [SourcesListComponent] });
    fixture = TestBed.createComponent(SourcesListComponent);
    root = fixture.nativeElement as HTMLElement;
    fixture.componentRef.setInput('snippets', [JIRA, FILE, CONFLUENCE]);
    fixture.detectChanges();
    (root.querySelector('.sources-toggle') as HTMLButtonElement).click();
    fixture.detectChanges();
  });

  afterEach(() => fixture.destroy());

  it('shows the issue key and links the Jira issue', () => {
    const row = rowOf('AINF-385 Request a laptop');
    expect(row.querySelector('.source-detail')?.textContent?.trim()).toBe('AINF-385');
    expect(row.querySelector('.action-link')?.getAttribute('href')).toBe(
      'https://jira.example/browse/AINF-385',
    );
  });

  it('calls a shared document what the source chips call it', () => {
    expect(rowOf('bap.pdf').textContent).toContain(CATALOG_FILES.en.chat['filter'].documents);
    TestBed.inject(LanguageService).set('nl');
    fixture.detectChanges();
    expect(rowOf('bap.pdf').textContent).toContain(CATALOG_FILES.nl.chat['filter'].documents);
    localStorage.removeItem(LANG_STORAGE_KEY);
  });

  it('shows the file path and links its bare drive-path form', () => {
    const row = rowOf('bap.pdf');
    expect(row.querySelector('.source-detail')?.textContent?.trim()).toBe('X:\\share\\plan.pdf'); // hygiene: allow
    expect(row.querySelector('.action-link')?.getAttribute('href')).toBe('X:/share/plan.pdf');
  });

  it('renders no detail line for a source without one', () => {
    expect(rowOf('Onboarding').querySelector('.source-detail')).toBeNull();
  });

  it('caps the thumbnails at four and sums up the rest', () => {
    const row = rowOf('Onboarding');
    expect(row.querySelectorAll('.thumb').length).toBe(4);
    const overflow = row.querySelector('.thumb-overflow');
    expect(overflow?.textContent?.trim()).toBe('+2');
    expect(overflow?.getAttribute('aria-label')).toBe('2 more images');
  });
});

describe('SourcesListComponent with paths the gateway changed', () => {
  it('keeps two documents with the same path apart, without a link or a path to copy', () => {
    TestBed.configureTestingModule({ imports: [SourcesListComponent] });
    const fixture = TestBed.createComponent(SourcesListComponent);
    const root = fixture.nativeElement as HTMLElement;
    const file = (id: string, documentKey: string): Snippet => ({
      ...FILE,
      id,
      url: '',
      metadata: { path: 'X:\\HR\\EMAIL-REMOVED.pdf' }, // hygiene: allow
      documentKey,
    });
    fixture.componentRef.setInput('snippets', [
      file('fs-1-0', 'document-1'),
      file('fs-1-1', 'document-1'),
      file('fs-2-0', 'document-2'),
    ]);
    fixture.detectChanges();
    (root.querySelector('.sources-toggle') as HTMLButtonElement).click();
    fixture.detectChanges();
    expect(root.querySelectorAll('.source-rows > li').length).toBe(2);
    expect(root.querySelector('.source-detail')?.textContent).toContain('EMAIL-REMOVED');
    expect(root.querySelector('[href]')).toBeNull();
    expect(root.querySelector('.action-btn')).toBeNull();
    fixture.destroy();
  });
});

describe('SourcesListComponent with project documents', () => {
  let fixture: ComponentFixture<SourcesListComponent>;
  let root: HTMLElement;

  function project(id: string, documentId: string, title: string): Snippet {
    return {
      id,
      source: 'project',
      title,
      url: '',
      score: 0.6,
      text: 'Clause 4 applies.',
      metadata: { projectId: 'p-1', documentId },
      // Never rendered: project images are not served in beta.1.
      images: [{ id: `img-${id}`, url: '/api/media/project/x', fileName: 'x.png' }],
    };
  }

  beforeEach(() => {
    TestBed.configureTestingModule({ imports: [SourcesListComponent] });
    fixture = TestBed.createComponent(SourcesListComponent);
    root = fixture.nativeElement as HTMLElement;
    fixture.componentRef.setInput('snippets', [
      project('prj-1-0', 'doc-a', 'Contract.pdf'),
      project('prj-1-1', 'doc-a', 'Contract.pdf'),
      project('prj-2-0', 'doc-b', 'Contract.pdf'),
    ]);
    fixture.detectChanges();
    (root.querySelector('.sources-toggle') as HTMLButtonElement).click();
    fixture.detectChanges();
  });

  afterEach(() => fixture.destroy());

  it('badges a project document, titles it with its name and offers no link or copy', () => {
    const row = root.querySelector('.source-rows > li') as HTMLElement;
    expect(row.querySelector('.source-badge')?.textContent?.trim()).toBe('Project');
    expect(row.querySelector('.source-title')?.textContent?.trim()).toBe('Contract.pdf');
    expect(root.querySelector('a')).toBeNull();
    expect(root.querySelector('[href]')).toBeNull();
    expect(root.querySelector('.action-btn')).toBeNull();
  });

  it('keeps two documents with the same name apart, and groups the chunks of one', () => {
    expect(root.querySelectorAll('.source-rows > li').length).toBe(2);
  });

  it('shows no images for a project document', () => {
    expect(root.querySelector('.thumb-row')).toBeNull();
    expect(root.querySelector('img')).toBeNull();
    expect(root.querySelector('[data-testid="image-unavailable"]')).toBeNull();
  });
});

describe('SourcesListComponent with the files of this chat (#413)', () => {
  let fixture: ComponentFixture<SourcesListComponent>;
  let root: HTMLElement;

  function file(id: string, documentId: string, title: string): Snippet {
    return {
      id,
      source: 'conversation',
      title,
      url: '',
      score: 0.6,
      text: 'Clause 4 applies.',
      metadata: { projectId: 'p-chat', documentId },
      images: [{ id: `img-${id}`, url: '/api/media/project/x', fileName: 'x.png' }],
    };
  }

  beforeEach(() => {
    TestBed.configureTestingModule({ imports: [SourcesListComponent] });
    fixture = TestBed.createComponent(SourcesListComponent);
    root = fixture.nativeElement as HTMLElement;
    fixture.componentRef.setInput('snippets', [
      file('cnv-1-0', 'doc-a', 'Contract.pdf'),
      file('cnv-1-1', 'doc-a', 'Contract.pdf'),
      file('cnv-2-0', 'doc-b', 'Contract.pdf'),
    ]);
    fixture.detectChanges();
    (root.querySelector('.sources-toggle') as HTMLButtonElement).click();
    fixture.detectChanges();
  });

  afterEach(() => fixture.destroy());

  it('badges it "This chat", by its name, with no link, copy or images', () => {
    const row = root.querySelector('.source-rows > li') as HTMLElement;
    expect(row.querySelector('.source-badge')?.textContent?.trim()).toBe('This chat');
    expect(row.querySelector('.source-title')?.textContent?.trim()).toBe('Contract.pdf');
    expect(root.querySelector('[href]')).toBeNull();
    expect(root.querySelector('.action-btn')).toBeNull();
    expect(root.querySelector('img')).toBeNull();
  });

  it('groups by document, keeping two files with the same name apart', () => {
    expect(root.querySelectorAll('.source-rows > li').length).toBe(2);
  });
});

describe('SourcesListComponent with the files of an incognito chat (#385)', () => {
  let fixture: ComponentFixture<SourcesListComponent>;
  let root: HTMLElement;

  function file(id: string, uploadId: string, title: string): Snippet {
    return {
      id,
      source: 'incognito',
      title,
      url: '',
      score: 0.6,
      text: 'Clause 4 applies.',
      metadata: { uploadId },
      images: [{ id: `img-${id}`, url: '/api/media/incognito/x', fileName: 'x.png' }],
    };
  }

  async function open(lang: 'en' | 'nl'): Promise<void> {
    TestBed.configureTestingModule({ imports: [SourcesListComponent] });
    TestBed.inject(LanguageService).set(lang);
    fixture = TestBed.createComponent(SourcesListComponent);
    root = fixture.nativeElement as HTMLElement;
    fixture.componentRef.setInput('snippets', [
      file('inc-0-a', 'up-a', 'Contract.pdf'),
      file('inc-1-a', 'up-a', 'Contract.pdf'),
      file('inc-2-b', 'up-b', 'Contract.pdf'),
    ]);
    fixture.detectChanges();
    (root.querySelector('.sources-toggle') as HTMLButtonElement).click();
    fixture.detectChanges();
    await fixture.whenStable();
    fixture.detectChanges();
  }

  afterEach(() => {
    fixture.destroy();
    localStorage.removeItem(LANG_STORAGE_KEY);
  });

  it.each([
    ['en', 'Incognito file'],
    ['nl', 'Incognitobestand'],
  ] as const)('badges it in %s, by its name, with no link, copy or images', async (lang, badge) => {
    await open(lang);
    const row = root.querySelector('.source-rows > li') as HTMLElement;
    expect(row.querySelector('.source-badge')?.textContent?.trim()).toBe(badge);
    expect(row.querySelector('.source-title')?.textContent?.trim()).toBe('Contract.pdf');
    expect(root.querySelector('[href]')).toBeNull();
    expect(root.querySelector('.action-btn')).toBeNull();
    expect(root.querySelector('.thumb-row')).toBeNull();
    expect(root.querySelector('img')).toBeNull();
  });

  it('groups by upload, keeping two files with the same name apart', async () => {
    await open('en');
    expect(root.querySelectorAll('.source-rows > li').length).toBe(2);
  });
});
