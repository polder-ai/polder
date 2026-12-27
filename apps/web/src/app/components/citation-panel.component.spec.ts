/**
 * `CitationPanelComponent` — two-way `snippet` model, and the panel's two
 * layouts with their keyboard handling.
 *
 * Mounted in a small host wired the way the chat page does it: `[(snippet)]`
 * on a signal, `modal` from the page's breakpoint, the panel's image cards
 * opening the shared image lightbox, and a chip button standing in for the
 * citation chip that opened the panel.
 *
 *   - Overlay (`modal`): a dialog that takes focus, keeps Tab inside, closes
 *     on Escape or a backdrop click and hands focus back to the chip; the
 *     lightbox opened over it gets Escape first.
 *   - Column: a named region beside the answer; focus stays on the chip, a
 *     live region announces the source, Tab moves on through the page, and
 *     Escape closes it only from inside.
 *   - In a page: when the chip that opened it has gone with its
 *     conversation, closing hands focus to the page's main region; before
 *     it has been open, the panel never moves focus.
 *
 * Only portable test APIs (no fake clocks or runner-specific spies), so the
 * file runs under Karma and Vitest alike.
 */

import { Component, signal } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import type { Snippet } from '@polder-ai/shared-types';

import { LANG_STORAGE_KEY } from '../i18n/i18n.config';
import { LanguageService } from '../i18n/language.service';
import { CitationPanelComponent } from './citation-panel.component';
import { ImageLightboxComponent, type SnippetImageRef } from './image-lightbox.component';

const SNIPPET: Snippet = {
  id: 'fs-2-19',
  source: 'filesystem',
  title: 'bap.pdf',
  url: 'file:///X:/share/plan.pdf',
  score: 1,
  text: 'Contents of the document.',
  metadata: { path: 'X:/share/plan.pdf', modified_at: '2026-09-01' },
};

const PROJECT_DOC: Snippet = {
  id: 'prj-1-4',
  source: 'project',
  title: 'Contract.pdf',
  url: '',
  score: 0.6,
  text: 'Clause 4 applies.',
  metadata: { projectId: 'p-1', documentId: 'doc-a' },
  images: [{ id: 'img-p', url: '/api/media/project/x', fileName: 'x.png' }],
};

const WITH_IMAGE: Snippet = {
  id: 'conf-1',
  source: 'confluence',
  title: 'Onboarding handbook',
  url: 'https://confluence.example/pages/1',
  score: 0.9,
  text: 'A buddy and a checklist.',
  metadata: { page_id: '1', space_key: 'HR' },
  images: [
    {
      id: 'img-1',
      url: '/api/media/confluence/img-1',
      fileName: 'checklist.png',
      caption: 'Checklist',
    },
  ],
};

@Component({
  imports: [CitationPanelComponent, ImageLightboxComponent],
  template: `
    <button type="button" class="chip">Source 1</button>
    <button type="button" class="chip-2">Source 2</button>
    <pl-citation-panel [(snippet)]="snippet" [modal]="modal()" (openImage)="image.set($event)" />
    <pl-image-lightbox [(ref)]="image" />
  `,
})
class PanelHostComponent {
  readonly snippet = signal<Snippet | null>(null);
  readonly modal = signal(true);
  readonly image = signal<SnippetImageRef | null>(null);
}

/** The panel in a page's main region, beside a chip of the conversation on screen. */
@Component({
  imports: [CitationPanelComponent],
  template: `
    <main tabindex="-1">
      @if (chipShown()) {
        <button type="button" class="chip">Source 1</button>
      }
      <pl-citation-panel [(snippet)]="snippet" [modal]="modal()" />
    </main>
  `,
})
class PageHostComponent {
  readonly snippet = signal<Snippet | null>(null);
  readonly modal = signal(false);
  readonly chipShown = signal(true);
}

describe('CitationPanelComponent', () => {
  let fixture: ComponentFixture<PanelHostComponent>;
  let host: PanelHostComponent;
  let root: HTMLElement;

  async function render(): Promise<void> {
    fixture.detectChanges();
    await fixture.whenStable();
  }

  function q<T extends HTMLElement>(selector: string): T {
    const el = root.querySelector<T>(selector);
    if (!el) {
      throw new Error(`nothing matches ${selector}`);
    }
    return el;
  }

  /** Dispatches a key on the focused element; it bubbles to the document listeners. */
  function press(key: string, shiftKey = false): KeyboardEvent {
    const event = new KeyboardEvent('keydown', { key, shiftKey, bubbles: true, cancelable: true });
    (document.activeElement ?? document.body).dispatchEvent(event);
    return event;
  }

  /** Focuses the chip and opens the panel with `snippet`, as a chip click does. */
  async function openFromChip(snippet: Snippet, chip = '.chip'): Promise<HTMLButtonElement> {
    const button = q<HTMLButtonElement>(chip);
    button.focus();
    host.snippet.set(snippet);
    await render();
    return button;
  }

  beforeEach(async () => {
    TestBed.configureTestingModule({ imports: [PanelHostComponent] });
    fixture = TestBed.createComponent(PanelHostComponent);
    host = fixture.componentInstance;
    root = fixture.nativeElement as HTMLElement;
    await render();
  });

  afterEach(() => {
    fixture.destroy();
    localStorage.removeItem(LANG_STORAGE_KEY);
  });

  it('renders nothing while no snippet is bound', () => {
    expect(root.querySelector('.panel')).toBeNull();
  });

  it('shows the bound snippet', () => {
    host.snippet.set(SNIPPET);
    fixture.detectChanges();

    expect(root.querySelector('.snippet-title')?.textContent?.trim()).toBe('bap.pdf');
    expect(root.querySelector('.snippet-text')?.textContent?.trim()).toBe(
      'Contents of the document.',
    );
    expect(root.querySelector('.path-text')?.textContent?.trim()).toBe('X:/share/plan.pdf');
  });

  it('shows a path the gateway changed, without a link or a copy button', () => {
    host.snippet.set({
      ...SNIPPET,
      url: '',
      metadata: { path: 'X:/share/EMAIL-REMOVED.pdf' },
      documentKey: 'document-1',
    });
    fixture.detectChanges();
    expect(root.querySelector('.path-text')?.textContent).toContain('EMAIL-REMOVED');
    expect(root.querySelector('[href]')).toBeNull();
    expect(root.querySelector('.path-copy')).toBeNull();
  });

  it('shows a project document by name with a Project label, no link, path or images', async () => {
    host.snippet.set(PROJECT_DOC);
    await render();
    expect(q('.snippet-title').textContent?.trim()).toBe('Contract.pdf');
    expect(q('.snippet-source').textContent?.trim()).toBe('Project');
    expect(q('.snippet-text').textContent).toContain('Clause 4 applies.');
    expect(root.querySelector('.snippet-link')).toBeNull();
    expect(root.querySelector('[href]')).toBeNull();
    expect(root.querySelector('.snippet-path')).toBeNull();
    expect(root.querySelector('img')).toBeNull();
    expect(root.querySelector('[data-testid="image-unavailable"]')).toBeNull();
  });

  it('shows a file of this chat (#413) as "This chat", with no link, path or images', async () => {
    host.snippet.set({ ...PROJECT_DOC, id: 'cnv-1-4', source: 'conversation' });
    await render();
    expect(q('.snippet-title').textContent?.trim()).toBe('Contract.pdf');
    expect(q('.snippet-source').textContent?.trim()).toBe('This chat');
    expect(root.querySelector('.snippet-link')).toBeNull();
    expect(root.querySelector('[href]')).toBeNull();
    expect(root.querySelector('img')).toBeNull();
    expect(root.querySelector('[data-testid="image-unavailable"]')).toBeNull();
  });

  it.each([
    ['en', 'Incognito files'],
    ['nl', 'Incognitobestanden'],
  ] as const)(
    'shows a file of an incognito chat (#385) with its own %s label, no link, path or images',
    async (lang, label) => {
      TestBed.inject(LanguageService).set(lang);
      host.snippet.set({
        ...PROJECT_DOC,
        id: 'inc-1-4',
        source: 'incognito',
        metadata: { uploadId: 'up-a' },
      });
      await render();
      expect(q('.snippet-title').textContent?.trim()).toBe('Contract.pdf');
      expect(q('.snippet-source').textContent?.trim()).toBe(label);
      expect(root.querySelector('.snippet-link')).toBeNull();
      expect(root.querySelector('[href]')).toBeNull();
      expect(root.querySelector('.snippet-path')).toBeNull();
      expect(root.querySelector('img')).toBeNull();
      expect(root.querySelector('[data-testid="image-unavailable"]')).toBeNull();
    },
  );

  it('clears the bound snippet when the close button is clicked', () => {
    host.snippet.set(SNIPPET);
    fixture.detectChanges();

    (root.querySelector('.panel-close') as HTMLButtonElement).click();
    fixture.detectChanges();

    expect(host.snippet()).toBeNull();
    expect(root.querySelector('.panel')).toBeNull();
  });

  describe('as a modal overlay (narrow screens)', () => {
    it('is a modal dialog on a backdrop that takes focus onto its close button', async () => {
      await openFromChip(SNIPPET);

      const panel = q('.panel');
      expect(panel.getAttribute('role')).toBe('dialog');
      expect(panel.getAttribute('aria-modal')).toBe('true');
      expect(panel.getAttribute('aria-label')).toBe('Source details');
      expect(root.querySelector('.backdrop')).not.toBeNull();
      expect(document.activeElement).toBe(q('.panel-close'));
      // Focus moved into it, so the live region has nothing to add.
      expect(q('[data-testid="citation-panel-live"]').textContent?.trim()).toBe('');
    });

    it('keeps Tab and Shift+Tab inside the panel', async () => {
      await openFromChip(SNIPPET);
      const close = q<HTMLButtonElement>('.panel-close');
      const copy = q<HTMLButtonElement>('.path-copy');

      // Shift+Tab from the first control wraps to the last one...
      expect(press('Tab', true).defaultPrevented).toBe(true);
      expect(document.activeElement).toBe(copy);
      // ...and Tab from the last one back to the first, never to the page.
      expect(press('Tab').defaultPrevented).toBe(true);
      expect(document.activeElement).toBe(close);
    });

    it('closes on Escape and hands focus back to the chip that opened it', async () => {
      const chip = await openFromChip(SNIPPET);

      press('Escape');
      await render();

      expect(host.snippet()).toBeNull();
      expect(root.querySelector('.panel')).toBeNull();
      expect(document.activeElement).toBe(chip);
    });

    it('closes on a backdrop click, with focus back on the chip', async () => {
      const chip = await openFromChip(SNIPPET);

      q('.backdrop').click();
      await render();

      expect(host.snippet()).toBeNull();
      expect(document.activeElement).toBe(chip);
    });

    it('leaves Escape to the lightbox opened over it: the topmost layer closes first', async () => {
      const chip = await openFromChip(WITH_IMAGE);
      const card = q<HTMLButtonElement>('.image-card');
      card.focus();
      card.click();
      await render();
      expect(root.querySelector('pl-image-lightbox .dialog')).not.toBeNull();
      expect(document.activeElement?.classList.contains('close-btn')).toBe(true);

      // Tab belongs to the lightbox now: the panel does not pull focus back.
      press('Tab');
      expect(document.activeElement?.closest('pl-image-lightbox')).not.toBeNull();

      press('Escape');
      await render();
      expect(root.querySelector('pl-image-lightbox .dialog')).toBeNull();
      expect(host.snippet()).toBe(WITH_IMAGE);
      expect(document.activeElement).toBe(card);

      press('Escape');
      await render();
      expect(host.snippet()).toBeNull();
      expect(document.activeElement).toBe(chip);
    });
  });

  describe('as a column beside the answer (wide screens)', () => {
    beforeEach(async () => {
      host.modal.set(false);
      await render();
    });

    it('is a named region, not a dialog, and leaves focus on the chip', async () => {
      const chip = await openFromChip(SNIPPET);

      const panel = q('.panel');
      expect(panel.tagName).toBe('ASIDE');
      expect(panel.hasAttribute('role')).toBe(false);
      expect(panel.hasAttribute('aria-modal')).toBe(false);
      expect(panel.getAttribute('aria-label')).toBe('Source details');
      expect(root.querySelector('.backdrop')).toBeNull();
      expect(root.querySelector('pl-citation-panel')?.classList.contains('panel-column')).toBe(
        true,
      );
      expect(document.activeElement).toBe(chip);
    });

    it('announces the source it opened, as focus stays on the chip', async () => {
      await openFromChip(SNIPPET);
      const live = q('[data-testid="citation-panel-live"]');
      expect(live.getAttribute('aria-live')).toBe('polite');
      expect(live.textContent?.trim()).toBe('Source opened beside the answer: bap.pdf');

      host.snippet.set(null);
      await render();
      // The same element: it stays, so its next text is announced too.
      expect(q('[data-testid="citation-panel-live"]')).toBe(live);
      expect(live.textContent?.trim()).toBe('');
    });

    it('does not trap Tab, and Escape closes it only while focus is inside', async () => {
      const chip = await openFromChip(SNIPPET);

      expect(press('Tab').defaultPrevented).toBe(false);
      press('Escape');
      await render();
      expect(host.snippet()).toBe(SNIPPET);

      q<HTMLButtonElement>('.panel-close').focus();
      press('Escape');
      await render();
      expect(host.snippet()).toBeNull();
      expect(document.activeElement).toBe(chip);
    });

    it('returns focus to the chip that last pointed it at a source', async () => {
      await openFromChip(SNIPPET);
      const second = await openFromChip(WITH_IMAGE, '.chip-2');
      expect(q('.snippet-title').textContent?.trim()).toBe('Onboarding handbook');

      const close = q<HTMLButtonElement>('.panel-close');
      close.focus();
      close.click();
      await render();

      expect(document.activeElement).toBe(second);
    });

    it('turns into the modal overlay, with focus inside, when the screen narrows', async () => {
      const chip = await openFromChip(SNIPPET);

      host.modal.set(true);
      await render();
      expect(q('.panel').getAttribute('role')).toBe('dialog');
      expect(document.activeElement).toBe(q('.panel-close'));

      press('Escape');
      await render();
      expect(document.activeElement).toBe(chip);
    });
  });
});

describe('CitationPanelComponent in a page', () => {
  let fixture: ComponentFixture<PageHostComponent>;
  let page: PageHostComponent;
  let root: HTMLElement;

  async function render(): Promise<void> {
    fixture.detectChanges();
    await fixture.whenStable();
  }

  beforeEach(async () => {
    (document.activeElement as HTMLElement | null)?.blur();
    TestBed.configureTestingModule({ imports: [PageHostComponent] });
    fixture = TestBed.createComponent(PageHostComponent);
    page = fixture.componentInstance;
    root = fixture.nativeElement as HTMLElement;
    await render();
  });

  afterEach(() => fixture.destroy());

  it('leaves focus alone while it has not been open', async () => {
    expect(document.activeElement).toBe(document.body);

    page.modal.set(true);
    await render();

    expect(document.activeElement).toBe(document.body);
  });

  it('hands focus to the main region when the chip that opened it has gone', async () => {
    root.querySelector<HTMLButtonElement>('.chip')!.focus();
    page.snippet.set(SNIPPET);
    await render();
    root.querySelector<HTMLButtonElement>('.panel-close')!.focus();

    // Another conversation replaces the one on screen: its chip goes, and
    // the page closes the panel.
    page.chipShown.set(false);
    page.snippet.set(null);
    await render();

    expect(root.querySelector('.panel')).toBeNull();
    expect(document.activeElement).toBe(root.querySelector('main'));
  });
});
