/**
 * Full-size overlay for a single `SnippetImage`, on a dimmed backdrop.
 *
 * Opened from three surfaces — the per-source thumbnail row
 * (`SourcesListComponent`), the citation side panel (`CitationPanelComponent`),
 * and the cited-images strip below a finished answer (`MessageComponent`) —
 * all funnelled up through `ChatPageComponent`, which owns the single
 * lightbox instance and drives it via the two-way `ref` model (`[(ref)]`,
 * same pattern as `CitationPanelComponent`'s `snippet`, not the
 * promise-based `SpecialsConfirmDialogComponent`, since there is no
 * confirm/cancel choice here — only open/closed).
 *
 * Closes on Escape, backdrop click, or the close button, each of which
 * clears `ref`. Focus moves to the close button on open and returns to
 * whatever was focused before on close. Tab and Shift+Tab cycle through the
 * dialog's controls (the trap the other dialogs share), so keyboard focus
 * never lands on the page behind the backdrop.
 */

import {
  Component,
  DOCUMENT,
  ElementRef,
  afterRenderEffect,
  computed,
  inject,
  model,
  viewChild,
} from '@angular/core';
import { TranslocoPipe } from '@jsverse/transloco';
import type { Snippet, SnippetImage } from '@polder-ai/shared-types';

import { trapTabKey } from './dialog-focus.util';
import { resolveMediaUrl, snippetHref } from './source-link.util';

/** Payload shared by every trigger surface and the lightbox itself. */
export interface SnippetImageRef {
  image: SnippetImage;
  /** The snippet this image belongs to — supplies the "Open source" link. */
  snippet: Snippet;
}

@Component({
  selector: 'pl-image-lightbox',
  host: { '(document:keydown)': 'onDocumentKeydown($event)' },
  imports: [TranslocoPipe],
  template: `
    @if (ref()?.image; as image) {
      <div
        class="backdrop"
        role="presentation"
        animate.enter="backdrop-enter"
        animate.leave="backdrop-leave"
        (click)="close()"
      >
        <div
          #dialog
          class="dialog"
          role="dialog"
          aria-modal="true"
          [attr.aria-label]="image.fileName || ('chat.image.alt' | transloco)"
          (click)="$event.stopPropagation()"
        >
          <button
            #closeBtn
            type="button"
            class="close-btn"
            [attr.aria-label]="'common.actions.close' | transloco"
            (click)="close()"
          >
            ✕
          </button>
          <img
            class="full-image"
            [src]="src()"
            [alt]="image.fileName || image.caption || ('chat.image.alt' | transloco)"
          />
          @if (image.fileName || image.caption || openHref()) {
            <div class="meta">
              @if (image.fileName) {
                <div class="file-name">{{ image.fileName }}</div>
              }
              @if (image.caption) {
                <p class="caption">{{ image.caption }}</p>
              }
              @if (openHref()) {
                <a
                  class="open-source"
                  [href]="openHref()"
                  target="_blank"
                  rel="noopener noreferrer"
                >
                  {{ 'chat.sources.openSource' | transloco }}
                </a>
              }
            </div>
          }
        </div>
      </div>
    }
  `,
  styles: [
    `
      .backdrop {
        position: fixed;
        inset: 0;
        background: rgba(0, 0, 0, 0.75);
        display: flex;
        align-items: center;
        justify-content: center;
        padding: 24px;
        z-index: 1100;
      }
      /* animate.enter / animate.leave classes: fade in, and back out along
         the same keyframes. The leave keeps its end state until Angular
         removes the element, and ignores clicks meanwhile. */
      .backdrop-enter {
        animation: pl-lightbox-fade-in 160ms ease-out;
      }
      .backdrop-leave {
        animation: pl-lightbox-fade-in 140ms ease-out reverse forwards;
        pointer-events: none;
      }
      @keyframes pl-lightbox-fade-in {
        from {
          opacity: 0;
        }
        to {
          opacity: 1;
        }
      }
      @media (prefers-reduced-motion: reduce) {
        .backdrop-enter,
        .backdrop-leave {
          animation: none;
        }
      }
      .dialog {
        position: relative;
        display: flex;
        flex-direction: column;
        align-items: center;
        max-width: min(90vw, 960px);
        max-height: 90vh;
        overflow-y: auto;
        background: var(--pl-bg);
        border: 1px solid var(--pl-border);
        border-radius: var(--pl-radius);
        padding: 20px;
        box-shadow: 0 24px 64px rgba(0, 0, 0, 0.35);
      }
      .close-btn {
        position: absolute;
        top: 10px;
        right: 10px;
        width: 32px;
        height: 32px;
        display: inline-flex;
        align-items: center;
        justify-content: center;
        border: 1px solid var(--pl-border);
        border-radius: 999px;
        background: var(--pl-bg-muted);
        color: var(--pl-fg);
        cursor: pointer;
        font-size: 0.9rem;
      }
      .close-btn:hover,
      .close-btn:focus-visible {
        background: var(--pl-hover);
      }
      /* The button can sit on the image: a halo in the dialog's colour keeps
         the focus ring off the picture. */
      .close-btn:focus-visible {
        box-shadow: 0 0 0 6px var(--pl-bg);
      }
      .full-image {
        max-width: 100%;
        max-height: 65vh;
        object-fit: contain;
        border-radius: 6px;
        background: var(--pl-bg-muted);
      }
      .meta {
        margin-top: 14px;
        align-self: stretch;
        max-width: 100%;
      }
      .file-name {
        font-weight: 600;
        font-size: 0.85rem;
        color: var(--pl-fg);
        font-family: var(--pl-font-mono);
        overflow-wrap: anywhere;
      }
      .caption {
        margin: 6px 0 0;
        color: var(--pl-fg-muted);
        font-size: 0.85rem;
        line-height: 1.5;
      }
      /* Underlined by the global link style (WCAG 1.4.1). */
      .open-source {
        display: inline-block;
        margin-top: 10px;
        color: var(--pl-accent);
        font-size: 0.85rem;
      }
    `,
  ],
})
export class ImageLightboxComponent {
  /** The image on show; `null` = closed. Closing clears it for the parent. */
  readonly ref = model<SnippetImageRef | null>(null);

  private readonly document = inject(DOCUMENT);
  private readonly dialog = viewChild<ElementRef<HTMLElement>>('dialog');
  private readonly closeBtn = viewChild<ElementRef<HTMLButtonElement>>('closeBtn');
  /** Element to restore focus to once the lightbox closes. */
  private previousFocus: HTMLElement | null = null;

  /** The ORIGINAL, deliberately — the tiles use the downscaled variant
   *  (resolveMediaThumbUrl), but here detail is the entire point. */
  readonly src = computed<string>(() => {
    const r = this.ref();
    return r ? resolveMediaUrl(r.image.url) : '';
  });

  /** "Open source" href — an image-level deeplink (e.g. the Confluence
   * attachment preview) wins over the owning snippet's url; filesystem
   * snippets link the bare drive-path form, same fallback rule as
   * CitationPanelComponent/SourcesListComponent. */
  readonly openHref = computed<string>(() => {
    const r = this.ref();
    if (!r) {
      return '';
    }
    if (r.image.sourceUrl) {
      return r.image.sourceUrl;
    }
    return snippetHref(r.snippet);
  });

  constructor() {
    // Focus management, run after the render that opened or closed the
    // dialog: once the close button exists it takes focus (remembering who
    // had it); once the dialog is gone, focus goes back there.
    afterRenderEffect(() => {
      const closeBtn = this.closeBtn()?.nativeElement;
      if (this.ref() && closeBtn) {
        this.previousFocus ??= this.document.activeElement as HTMLElement | null;
        closeBtn.focus();
      } else if (!this.ref() && this.previousFocus) {
        const target = this.previousFocus;
        this.previousFocus = null;
        target.focus();
      }
    });
  }

  close(): void {
    this.ref.set(null);
  }

  /** Document-level keydown (host listener): Escape closes, Tab stays in the dialog. */
  protected onDocumentKeydown(event: KeyboardEvent): void {
    if (!this.ref()) {
      return;
    }
    if (event.key === 'Escape') {
      this.close();
      return;
    }
    const dialog = this.dialog()?.nativeElement;
    if (dialog) {
      trapTabKey(event, dialog);
    }
  }
}
