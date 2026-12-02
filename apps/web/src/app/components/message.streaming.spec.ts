/**
 * RAF-throttle behaviour for the streaming markdown render.
 *
 * Simulates a 100-token burst and asserts the throttled flush count stays
 * well below 1:1 (heuristic ≤ 10 flushes during the burst). Once `streaming`
 * flips to false, the final value is published synchronously so the user sees
 * the complete answer.
 */

import { ComponentFixture, TestBed } from '@angular/core/testing';

import type { ChatMessage } from '../models/chat-message.model';
import { MessageComponent } from './message.component';

function makeMsg(
  partial: Partial<ChatMessage> & Pick<ChatMessage, 'role' | 'content'>,
): ChatMessage {
  return {
    id: 'msg-stream',
    createdAt: 0,
    ...partial,
  };
}

describe('MessageComponent streaming throttle', () => {
  let fixture: ComponentFixture<MessageComponent>;
  let component: MessageComponent;
  let pendingRafs: Array<() => void>;
  let originalRaf: typeof requestAnimationFrame | undefined;
  let originalCaf: typeof cancelAnimationFrame | undefined;

  beforeEach(async () => {
    pendingRafs = [];
    originalRaf = (window as { requestAnimationFrame?: typeof requestAnimationFrame })
      .requestAnimationFrame;
    originalCaf = (window as { cancelAnimationFrame?: typeof cancelAnimationFrame })
      .cancelAnimationFrame;
    // Manual RAF queue so we can flush deterministically. Uses an integer
    // handle; cancel removes the entry without reordering surrounding ones.
    (
      window as unknown as { requestAnimationFrame: typeof requestAnimationFrame }
    ).requestAnimationFrame = ((cb: FrameRequestCallback) => {
      pendingRafs.push(() => cb(performance.now()));
      return pendingRafs.length;
    }) as typeof requestAnimationFrame;
    (
      window as unknown as { cancelAnimationFrame: typeof cancelAnimationFrame }
    ).cancelAnimationFrame = ((handle: number) => {
      const idx = handle - 1;
      if (idx >= 0 && idx < pendingRafs.length) {
        pendingRafs[idx] = () => undefined;
      }
    }) as typeof cancelAnimationFrame;

    await TestBed.configureTestingModule({
      imports: [MessageComponent],
    }).compileComponents();
    fixture = TestBed.createComponent(MessageComponent);
    component = fixture.componentInstance;
  });

  afterEach(() => {
    if (originalRaf) {
      (
        window as unknown as { requestAnimationFrame: typeof requestAnimationFrame }
      ).requestAnimationFrame = originalRaf;
    }
    if (originalCaf) {
      (
        window as unknown as { cancelAnimationFrame: typeof cancelAnimationFrame }
      ).cancelAnimationFrame = originalCaf;
    }
  });

  function flushOneFrame(): void {
    const queued = pendingRafs;
    pendingRafs = [];
    for (const fn of queued) {
      fn();
    }
  }

  it('coalesces a 100-token burst into ≤ 10 flushes during streaming', () => {
    let content = '';
    fixture.componentRef.setInput(
      'message',
      makeMsg({ role: 'assistant', content, streaming: true }),
    );
    fixture.detectChanges();
    const baseline = component.renderCount();

    // 100 token chunks. Between each, we flush ZERO frames except every 10th
    // chunk to mirror what the browser would do during a sustained burst.
    for (let i = 1; i <= 100; i += 1) {
      content += `tok${i} `;
      fixture.componentRef.setInput(
        'message',
        makeMsg({ role: 'assistant', content, streaming: true }),
      );
      fixture.detectChanges();
      if (i % 10 === 0) {
        flushOneFrame();
      }
    }
    flushOneFrame();
    const flushes = component.renderCount() - baseline;
    expect(flushes).toBeLessThanOrEqual(10);
  });

  it('publishes the final value immediately when streaming flips to false', () => {
    fixture.componentRef.setInput(
      'message',
      makeMsg({ role: 'assistant', content: 'partial', streaming: true }),
    );
    fixture.detectChanges();
    // No frame flush yet — throttledRendered may still be empty.
    fixture.componentRef.setInput(
      'message',
      makeMsg({ role: 'assistant', content: 'final answer', streaming: false }),
    );
    fixture.detectChanges();
    expect(component.throttledRendered()).toContain('final answer');
  });
});
