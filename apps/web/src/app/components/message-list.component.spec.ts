/**
 * Unit tests for `MessageListComponent`'s empty chat: what the parent projects
 * (the start screen) shows outside the live region, and that region is always
 * in the DOM.
 */

import { Component, signal } from '@angular/core';
import { TestBed } from '@angular/core/testing';

import type { ChatMessage } from '../models/chat-message.model';
import { MessageListComponent } from './message-list.component';

@Component({
  imports: [MessageListComponent],
  template: `
    <pl-message-list [messages]="messages()" [loading]="loading()">
      <p class="start">Good morning</p>
    </pl-message-list>
  `,
})
class HostComponent {
  readonly messages = signal<ChatMessage[]>([]);
  readonly loading = signal(false);
}

describe('MessageListComponent, empty chat', () => {
  function render() {
    const fixture = TestBed.createComponent(HostComponent);
    fixture.detectChanges();
    return { fixture, root: fixture.nativeElement as HTMLElement };
  }

  it('shows the projected start screen outside the live region', () => {
    const { root } = render();
    const log = root.querySelector('[role="log"]')!;
    const start = root.querySelector('.start')!;
    expect(log.getAttribute('aria-live')).toBe('polite');
    expect(log.textContent?.trim()).toBe('');
    expect(start.closest('[aria-live]')).toBeNull();
  });

  it('keeps the same live region when the first message arrives', () => {
    const { fixture, root } = render();
    const log = root.querySelector('[role="log"]')!;
    expect(log.classList).toContain('scroller-empty');

    fixture.componentInstance.messages.set([
      { id: 'u1', role: 'user', content: 'Where is the contract?', createdAt: 0 },
    ]);
    fixture.detectChanges();

    expect(root.querySelector('[role="log"]')).toBe(log);
    expect(log.classList).not.toContain('scroller-empty');
    expect(log.textContent).toContain('Where is the contract?');
  });

  it('gives a loading chat its room back', () => {
    const { fixture, root } = render();
    fixture.componentInstance.loading.set(true);
    fixture.detectChanges();
    expect(root.querySelector('.scroller-empty')).toBeNull();
  });
});
