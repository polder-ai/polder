/**
 * `CowComponent`: what she does at rest, on a click, on a drag, when the first
 * question is sent, and that nothing keeps running afterwards. jsdom has no
 * layout, so the test gives her an area of 1200 px and a composer at (200, 600);
 * timers, frames and the clock are fake.
 */

import { type ComponentFixture, TestBed } from '@angular/core/testing';
import type { MockInstance } from 'vitest';

import { LANG_STORAGE_KEY } from '../../i18n/i18n.config';
import { LanguageService } from '../../i18n/language.service';
import { COW_LINES, CowComponent, NAP_MS } from './cow.component';

const HOME = 'translate(872px, 529px)';

function rect(top: number, left: number, right: number, height: number): DOMRect {
  return { top, left, right, height } as DOMRect;
}

describe('CowComponent', () => {
  let fixture: ComponentFixture<CowComponent>;
  let ground: HTMLElement;
  let reduced: boolean;
  let hidden: boolean;
  let matchMediaDescriptor: PropertyDescriptor | undefined;

  const root = (): HTMLElement => fixture.nativeElement as HTMLElement;
  const cow = (): HTMLElement | null => root().querySelector('[data-testid="cow"]');
  const body = (): Element => root().querySelector('[data-testid="cow-body"]')!;
  const pose = (): string | undefined => cow()?.dataset['pose'];
  const says = (): string | undefined =>
    root().querySelector('[data-testid="cow-says"]')?.textContent?.trim();
  const x = (): number => Number(/translate\((-?[\d.]+)px/.exec(cow()!.style.transform)![1]);

  function advance(ms: number): void {
    vi.advanceTimersByTime(ms);
    fixture.detectChanges();
  }

  /** Her timers and frames that still wait, once Angular's own scheduled render has run. */
  function running(): number {
    vi.advanceTimersByTime(50);
    return vi.getTimerCount();
  }

  /** The frames she asked for: Angular schedules its renders with some as well. */
  function cowFrames(spy: MockInstance<typeof requestAnimationFrame>): number {
    const { onFrame } = fixture.componentInstance as unknown as { onFrame: FrameRequestCallback };
    return spy.mock.calls.filter(([callback]) => callback === onFrame).length;
  }

  function pointer(type: string, clientX: number, clientY: number, init: PointerEventInit = {}) {
    const event = new PointerEvent(type, {
      pointerId: 1,
      isPrimary: true,
      button: 0,
      bubbles: true,
      cancelable: true,
      clientX,
      clientY,
      ...init,
    });
    body().dispatchEvent(event);
    fixture.detectChanges();
    return event;
  }

  function click(): void {
    pointer('pointerdown', 900, 560);
    pointer('pointerup', 900, 560);
  }

  function presence(value: string): void {
    fixture.componentRef.setInput('presence', value);
    fixture.detectChanges();
  }

  function render(hour = 10): void {
    vi.setSystemTime(new Date(2026, 4, 15, hour));
    fixture = TestBed.createComponent(CowComponent);
    const host = root();
    host.getBoundingClientRect = () => rect(0, 0, 1200, 800);
    Object.defineProperty(host, 'clientWidth', { value: 1200 });
    fixture.componentRef.setInput('ground', ground);
    fixture.detectChanges();
  }

  beforeEach(() => {
    vi.useFakeTimers({
      toFake: [
        'setTimeout',
        'clearTimeout',
        'requestAnimationFrame',
        'cancelAnimationFrame',
        'performance',
        'Date',
      ],
    });
    reduced = false;
    hidden = false;
    ground = document.createElement('div');
    ground.append(document.createElement('div'));
    ground.firstElementChild!.getBoundingClientRect = () => rect(600, 200, 1000, 90);
    matchMediaDescriptor = Object.getOwnPropertyDescriptor(window, 'matchMedia');
    Object.defineProperty(window, 'matchMedia', {
      configurable: true,
      value: (query: string) => ({ matches: query.includes('reduced-motion') && reduced }),
    });
    Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden });
    // jsdom has no pointer capture.
    Object.defineProperty(Element.prototype, 'setPointerCapture', {
      configurable: true,
      value: vi.fn(),
    });
  });

  afterEach(() => {
    fixture.destroy();
    vi.useRealTimers();
    vi.restoreAllMocks();
    Reflect.deleteProperty(document, 'hidden');
    Reflect.deleteProperty(Element.prototype, 'setPointerCapture');
    if (matchMediaDescriptor) Object.defineProperty(window, 'matchMedia', matchMediaDescriptor);
    else Reflect.deleteProperty(window, 'matchMedia');
    localStorage.removeItem(LANG_STORAGE_KEY);
  });

  it('stands on the composer at the right, out of reach of assistive technology', () => {
    render();
    expect(cow()!.style.transform).toBe(HOME);
    expect(pose()).toBe('still');
    expect(root().getAttribute('aria-hidden')).toBe('true');
    expect(root().querySelector('[tabindex], button, a, input')).toBeNull();
  });

  it('has short bursts with stillness in between, and no frames at rest', () => {
    vi.spyOn(Math, 'random').mockReturnValue(0.99);
    const frames = vi.spyOn(globalThis, 'requestAnimationFrame');
    render();
    advance(6200);
    expect(pose()).toBe('graze');
    advance(2200);
    expect(pose()).toBe('still');
    advance(2600);
    expect(pose()).toBe('still');
    expect(cowFrames(frames)).toBe(0);
  });

  it('looks down while the user types', () => {
    render();
    fixture.componentInstance.look();
    fixture.detectChanges();
    expect(pose()).toBe('look');
    advance(1200);
    expect(pose()).toBe('still');
  });

  it('hops and says the next line for each click', () => {
    render();
    click();
    expect(pose()).toBe('hop');
    expect(says()).toBe('Moo!');
    advance(COW_LINES[0]!.ms);
    expect(pose()).toBe('still');
    expect(says()).toBeUndefined();
    click();
    expect(says()).toBe('Tip: Shift+Enter starts a new line.');
    TestBed.inject(LanguageService).set('nl');
    fixture.detectChanges();
    expect(says()).toBe('Tip: met Shift+Enter begin je een nieuwe regel.');
  });

  it('keeps the focus where it is when she is clicked', () => {
    render();
    const event = new MouseEvent('mousedown', { bubbles: true, cancelable: true });
    body().dispatchEvent(event);
    expect(event.defaultPrevented).toBe(true);
  });

  it('takes a small movement as a click, and a larger one as a drag', () => {
    render();
    pointer('pointerdown', 900, 560);
    pointer('pointermove', 903, 563);
    expect(cow()!.style.transform).toBe(HOME);
    pointer('pointerup', 903, 563);
    expect(says()).toBe('Moo!');

    advance(5000);
    pointer('pointerdown', 900, 560);
    pointer('pointermove', 900, 555);
    expect(pose()).toBe('drag');
    pointer('pointerup', 900, 555);
    expect(says()).toBeUndefined();
  });

  it('follows the pointer inside the area, falls, and walks back to her spot', () => {
    render();
    pointer('pointerdown', 900, 560);
    pointer('pointermove', 500, 260);
    expect(cow()!.style.transform).toBe('translate(472px, 229px)');
    pointer('pointermove', -5000, -5000);
    // jsdom's short form of (0, 0).
    expect(cow()!.style.transform).toBe('translate(0px)');
    pointer('pointermove', 500, 260);
    pointer('pointercancel', 500, 260);
    advance(2000);
    expect(pose()).toBe('walk');
    expect(x()).toBeGreaterThan(472);
    expect(x()).toBeLessThan(872);
    advance(6000);
    expect(cow()!.style.transform).toBe(HOME);
    expect(pose()).toBe('still');
  });

  it('turns around to walk to the left', () => {
    render();
    pointer('pointerdown', 900, 560);
    pointer('pointermove', 1200, 400);
    pointer('pointercancel', 1200, 400);
    advance(1300);
    expect(pose()).toBe('walk');
    expect(cow()!.classList).toContain('flip');
    advance(3000);
    expect(cow()!.classList).not.toContain('flip');
    expect(cow()!.style.transform).toBe(HOME);
  });

  it('ignores another button and a second finger', () => {
    render();
    expect(pointer('pointerdown', 900, 560, { button: 2 }).defaultPrevented).toBe(false);
    expect(pointer('pointerdown', 900, 560, { isPrimary: false }).defaultPrevented).toBe(false);
    pointer('pointerup', 900, 560);
    expect(says()).toBeUndefined();
  });

  it('falls asleep after two quiet minutes; a click or typing wakes her', () => {
    render();
    advance(NAP_MS - 1);
    expect(pose()).not.toBe('sleep');
    advance(1);
    expect(pose()).toBe('sleep');
    click();
    expect(says()).toBe("Huh? I'm awake!");
    expect(pose()).toBe('still');
    advance(NAP_MS);
    expect(pose()).toBe('sleep');
    fixture.componentInstance.look();
    fixture.detectChanges();
    expect(pose()).toBe('look');
  });

  it.each([
    [22, 'still'],
    [23, 'sleep'],
    [5, 'sleep'],
    [6, 'still'],
  ])('at %i:00 she starts %s', (hour, expected) => {
    render(hour);
    expect(pose()).toBe(expected);
  });

  it('hops off the edge when the first question is sent, and is back for a new chat', () => {
    render();
    const frames = vi.spyOn(globalThis, 'requestAnimationFrame');
    presence('leaving');
    expect(pose()).toBe('walk');
    advance(200);
    expect(cowFrames(frames)).toBeGreaterThan(5);
    expect(x()).toBeGreaterThan(872);
    expect(cow()!.style.opacity).toBe('1');
    advance(300);
    expect(pose()).toBe('drag');
    expect(Number(cow()!.style.opacity)).toBeLessThan(1);
    // A short answer was ready before she was gone.
    presence('away');
    expect(cow()).not.toBeNull();
    advance(2000);
    expect(cow()).toBeNull();
    expect(running()).toBe(0);
    presence('here');
    expect(cow()!.style.transform).toBe(HOME);
  });

  it('is fully visible again when a new chat opens during her hop', () => {
    render();
    presence('leaving');
    advance(500);
    presence('here');
    expect(cow()!.style.opacity).toBe('');
    expect(cow()!.style.transform).toBe(HOME);
  });

  it('is gone at once when another chat opens', () => {
    render();
    presence('away');
    expect(cow()).toBeNull();
    expect(running()).toBe(0);
    // A question in that chat does not bring her back.
    presence('leaving');
    expect(cow()).toBeNull();
  });

  describe('with reduced motion', () => {
    beforeEach(() => (reduced = true));

    it('stands still, also while the user types', () => {
      render();
      fixture.componentInstance.look();
      advance(60_000);
      expect(pose()).toBe('still');
    });

    it('answers a click with the bubble only', () => {
      render();
      click();
      expect(says()).toBe('Moo!');
      expect(pose()).toBe('still');
    });

    it('is put straight home after a drop, and hidden at once when a question is sent', () => {
      const frames = vi.spyOn(globalThis, 'requestAnimationFrame');
      render();
      pointer('pointerdown', 900, 560);
      pointer('pointermove', 500, 260);
      pointer('pointerup', 500, 260);
      expect(cow()!.style.transform).toBe(HOME);
      presence('leaving');
      expect(cow()).toBeNull();
      expect(cowFrames(frames)).toBe(0);
    });
  });

  it('stops everything while the tab is hidden', () => {
    render();
    pointer('pointerdown', 900, 560);
    pointer('pointermove', 500, 260);
    pointer('pointercancel', 500, 260);
    advance(100);
    hidden = true;
    document.dispatchEvent(new Event('visibilitychange'));
    fixture.detectChanges();
    expect(running()).toBe(0);
    expect(cow()!.style.transform).toBe(HOME);
    hidden = false;
    document.dispatchEvent(new Event('visibilitychange'));
    expect(vi.getTimerCount()).toBeGreaterThan(0);
  });

  it.each(['rest', 'drag', 'fall'])('leaves nothing running when destroyed (%s)', (state) => {
    render();
    const el = body();
    const removed = vi.spyOn(el, 'removeEventListener');
    if (state !== 'rest') {
      pointer('pointerdown', 900, 560);
      pointer('pointermove', 500, 260);
    }
    if (state === 'fall') pointer('pointercancel', 500, 260);
    fixture.destroy();
    expect(running()).toBe(0);
    if (state !== 'rest') {
      expect(removed.mock.calls.map(([type]) => type)).toEqual(
        expect.arrayContaining(['pointermove', 'pointerup', 'pointercancel', 'lostpointercapture']),
      );
    }
  });
});
