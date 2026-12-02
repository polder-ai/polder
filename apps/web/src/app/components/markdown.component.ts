/**
 * `<markdown [data]="…" (ready)="…" />`: renders a chat answer's Markdown into its own element.
 *
 * The answer is untrusted model output. The renderer (MARKDOWN_RENDERER, by default
 * renderChatMarkdown from app.highlight.ts) turns it into HTML, and Angular's built-in
 * DomSanitizer (SecurityContext.HTML) cleans that HTML before it reaches the DOM. Never mark
 * this HTML as trusted to skip the sanitizer: it is the last layer between the model's output
 * and the page.
 *
 * Rendering is imperative (`host.innerHTML`), not an `[innerHTML]` binding, and synchronous:
 * MessageComponent calls `render()` with an unchanged string to restore links its link gate
 * turned into text, which a binding would not write again. `ready` fires after every render,
 * once the new DOM is in place, and carries the element that holds it.
 */

import {
  Component,
  ElementRef,
  InjectionToken,
  SecurityContext,
  effect,
  inject,
  input,
  output,
  untracked,
} from '@angular/core';
import { DomSanitizer } from '@angular/platform-browser';

import { renderChatMarkdown } from '../app.highlight';

/**
 * Markdown to (unsanitized) HTML. The default is the chat page's marked setup; tests override it
 * to feed the sanitizer hostile HTML directly.
 */
export const MARKDOWN_RENDERER = new InjectionToken<(markdown: string) => string>(
  'MARKDOWN_RENDERER',
  { factory: () => renderChatMarkdown },
);

@Component({
  selector: 'markdown',
  template: '',
})
export class MarkdownComponent {
  private readonly host = inject<ElementRef<HTMLElement>>(ElementRef);
  private readonly sanitizer = inject(DomSanitizer);
  private readonly renderer = inject(MARKDOWN_RENDERER);

  /** The Markdown to render. */
  readonly data = input<string>('');
  /** Emitted after each render, with the new content in the DOM: the element that holds it. */
  readonly ready = output<HTMLElement>();

  constructor() {
    // Runs during change detection, so a new `data` is on the page when detectChanges returns.
    effect(() => {
      const markdown = this.data();
      // Untracked: whatever `ready` listeners read must not re-run this effect.
      untracked(() => this.render(markdown));
    });
  }

  /**
   * Renders `markdown`, replacing the element's whole content (also DOM changed since the last
   * render), then emits `ready`.
   */
  render(markdown: string): void {
    // String(): a SafeHtml from an overridden renderer must not get past the sanitizer either.
    const html = this.sanitizer.sanitize(SecurityContext.HTML, String(this.renderer(markdown)));
    // The only raw HTML sink for answers, fed by the sanitizer right above. Should the CSP ever
    // require Trusted Types, create the policy for it here.
    this.host.nativeElement.innerHTML = html ?? '';
    this.ready.emit(this.host.nativeElement);
  }
}
