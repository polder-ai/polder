/**
 * Images from an old answer whose source the user's role no longer grants
 * (roles and permissions, plan §4.6): the message's image strip, the
 * sources list and the citation panel show a X * beschikbaar" tile instead of requesting the image (the media route would
 * refuse it) — no broken image, nothing to open. Without roles, and for a
 * granted source, the thumbnails render as before. A document the user added
 * (project, this chat, incognito) never shows images (none are served in
 * beta.1), also not as placeholders, and its sources row has no link.
 */

import { type WritableSignal, signal } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import type { EffectiveAccess, Snippet } from '@polder-ai/shared-types';

import type { ChatMessage } from '../models/chat-message.model';
import { CURRENT_ACCESS, type CurrentAccess } from '../services/access.util';
import { CitationPanelComponent } from './citation-panel.component';
import { MessageComponent } from './message.component';

const CONFLUENCE: Snippet = {
  id: 'conf-1',
  source: 'confluence',
  title: 'Organogram',
  url: 'https://confluence.example.invalid/pages/1',
  score: 0.9,
  text: 'The organization chart.',
  metadata: { page_id: '1', space_key: 'HR' },
  images: [{ id: 'img-1', url: '/api/media/confluence/img-1', fileName: 'organogram.png' }],
};

const ANSWER: ChatMessage = {
  id: 'a1',
  role: 'assistant',
  content: 'See [conf-1].',
  createdAt: 0,
  citations: [{ snippetId: CONFLUENCE.id, positions: [0] }],
  snippets: [CONFLUENCE],
};

/** A role that no longer has Confluence. */
const WITHOUT_CONFLUENCE: EffectiveAccess = {
  basis: 'role',
  roles: [{ id: 'r-fin', label: 'Finance' }],
  sources: ['filesystem'],
  features: { localChat: true, documents: false },
  unavailable: [],
};

describe('images of a source the role no longer grants', () => {
  let access: WritableSignal<CurrentAccess>;

  beforeEach(() => {
    access = signal<CurrentAccess>(null);
    TestBed.configureTestingModule({
      providers: [{ provide: CURRENT_ACCESS, useValue: access }],
    });
  });

  async function renderAnswer(): Promise<ComponentFixture<MessageComponent>> {
    const fixture = TestBed.createComponent(MessageComponent);
    fixture.componentRef.setInput('message', ANSWER);
    fixture.detectChanges();
    await new Promise<void>((resolve) => setTimeout(resolve));
    fixture.detectChanges();
    // Open the sources list, so its thumbnails render too.
    (fixture.nativeElement as HTMLElement)
      .querySelector<HTMLButtonElement>('.sources-toggle')
      ?.click();
    fixture.detectChanges();
    return fixture;
  }

  it('renders the thumbnails as before without roles', async () => {
    const root = (await renderAnswer()).nativeElement as HTMLElement;

    expect(root.querySelectorAll('.strip-thumb img').length).toBe(1);
    expect(root.querySelectorAll('.thumb img').length).toBe(1);
    expect(root.querySelector('[data-testid="image-unavailable"]')).toBeNull();
  });

  it('shows placeholders in the image strip and the sources list, and requests nothing', async () => {
    access.set(WITHOUT_CONFLUENCE);
    const root = (await renderAnswer()).nativeElement as HTMLElement;

    expect(root.querySelector('img')).toBeNull();
    const placeholders = Array.from(root.querySelectorAll('[data-testid="image-unavailable"]'));
    expect(placeholders.length).toBe(2);
    for (const p of placeholders) {
      expect(p.textContent?.trim()).toBe('Image not available');
      expect(p.tagName).toBe('SPAN');
    }
  });

  it('shows a placeholder card in the citation panel', () => {
    access.set(WITHOUT_CONFLUENCE);
    const fixture = TestBed.createComponent(CitationPanelComponent);
    fixture.componentRef.setInput('snippet', CONFLUENCE);
    fixture.detectChanges();
    const root = fixture.nativeElement as HTMLElement;

    expect(root.querySelector('img')).toBeNull();
    expect(root.querySelector('.image-card button, button.image-card')).toBeNull();
    const card = root.querySelector('[data-testid="image-unavailable"]');
    expect(card?.textContent).toContain('Image not available');
    expect(card?.textContent).toContain('organogram.png');
  });
});

describe('a cited document the user added', () => {
  const OWN: Snippet = {
    id: 'prj-1-0',
    source: 'project',
    title: 'Contract.pdf',
    url: '',
    score: 0.7,
    text: 'Clause 4 applies.',
    metadata: { projectId: 'p-1', documentId: 'd-1' },
    images: [{ id: 'img-p', url: '/api/media/project/img-p', fileName: 'scan.png' }],
  };

  it.each([
    ['project', 'Project'],
    ['conversation', 'This chat'],
    ['incognito', 'Incognito file'],
  ] as const)(
    'renders no image strip, no thumbnail, no placeholder and no link for %s (#385)',
    async (source, badge) => {
      const snippet: Snippet = { ...OWN, source };
      TestBed.configureTestingModule({
        providers: [{ provide: CURRENT_ACCESS, useValue: signal(null) }],
      });
      const fixture = TestBed.createComponent(MessageComponent);
      fixture.componentRef.setInput('message', {
        id: 'a2',
        role: 'assistant',
        content: 'See [prj-1-0].',
        createdAt: 0,
        citations: [{ snippetId: snippet.id, positions: [0] }],
        snippets: [snippet],
      } satisfies ChatMessage);
      fixture.detectChanges();
      await new Promise<void>((resolve) => setTimeout(resolve));
      fixture.detectChanges();
      const root = fixture.nativeElement as HTMLElement;
      root.querySelector<HTMLButtonElement>('.sources-toggle')?.click();
      fixture.detectChanges();

      expect(root.querySelector('[data-testid="msg-image-strip"]')).toBeNull();
      expect(root.querySelector('img')).toBeNull();
      expect(root.querySelector('[data-testid="image-unavailable"]')).toBeNull();
      expect(root.querySelector('.source-title')?.textContent?.trim()).toBe('Contract.pdf');
      expect(root.querySelector('.source-badge')?.textContent?.trim()).toBe(badge);
      expect(root.querySelector('.source-rows a[href]')).toBeNull();
    },
  );
});
