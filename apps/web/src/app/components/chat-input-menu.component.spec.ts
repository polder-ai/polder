/**
 * Unit tests for `ChatInputMenuComponent`: the WAI-ARIA menu button of the
 * composer.
 *
 * Covers the trigger's ARIA attributes, opening by click and by arrow keys
 * (Enter and Space press a native button, which fires `click`; jsdom does not
 * synthesize that, so the tests use `click()` for them), arrow/Home/End
 * navigation with wrap, Escape and Tab, closing on an outside pointer press
 * or focus move, and picking an item.
 *
 * Only portable test APIs (no fake clocks or runner-specific spies), so the
 * file runs under Karma and Vitest alike.
 */

import { type ComponentFixture, TestBed } from '@angular/core/testing';

import { ChatInputMenuComponent, type ChatInputMenuItem } from './chat-input-menu.component';

const ITEMS: ChatInputMenuItem[] = [
  { id: 'one', labelKey: 'chat.input.chatOnly', icon: 'document', testId: 'item-one' },
  { id: 'two', labelKey: 'chat.input.chatOnly', icon: 'document', testId: 'item-two' },
  { id: 'three', labelKey: 'chat.input.chatOnly', icon: 'document', testId: 'item-three' },
];

describe('ChatInputMenuComponent', () => {
  let fixture: ComponentFixture<ChatInputMenuComponent>;
  let outside: HTMLButtonElement;

  async function render(): Promise<void> {
    fixture.detectChanges();
    await fixture.whenStable();
    fixture.detectChanges();
  }

  function root(): HTMLElement {
    return fixture.nativeElement as HTMLElement;
  }

  function trigger(): HTMLButtonElement {
    return root().querySelector('[data-testid="composer-more"]') as HTMLButtonElement;
  }

  function panel(): HTMLElement {
    return root().querySelector('[role="menu"]') as HTMLElement;
  }

  function item(id: string): HTMLButtonElement {
    return root().querySelector(`[data-testid="item-${id}"]`) as HTMLButtonElement;
  }

  function key(target: HTMLElement, name: string): KeyboardEvent {
    const event = new KeyboardEvent('keydown', { key: name, bubbles: true, cancelable: true });
    target.dispatchEvent(event);
    return event;
  }

  async function openByClick(): Promise<void> {
    trigger().click();
    await render();
  }

  beforeEach(async () => {
    TestBed.configureTestingModule({ imports: [ChatInputMenuComponent] });
    fixture = TestBed.createComponent(ChatInputMenuComponent);
    fixture.componentRef.setInput('items', ITEMS);
    outside = document.createElement('button');
    document.body.appendChild(outside);
    await render();
  });

  afterEach(() => {
    outside.remove();
    fixture.destroy();
  });

  it('names the trigger and wires it to the menu', () => {
    expect(trigger().type).toBe('button');
    expect(trigger().getAttribute('aria-haspopup')).toBe('menu');
    expect(trigger().getAttribute('aria-expanded')).toBe('false');
    expect(trigger().getAttribute('aria-label')).toBe('More actions');
    expect(trigger().getAttribute('title')).toBe('More actions');
    expect(trigger().getAttribute('aria-controls')).toBe(panel().id);
    expect(panel().getAttribute('aria-labelledby')).toBe(trigger().id);
    expect(panel().hidden).toBe(true);
  });

  it('renders the items as menuitems out of the tab order, with their test ids and label', () => {
    const items = Array.from(panel().querySelectorAll<HTMLElement>('[role="menuitem"]'));
    expect(items.map((el) => el.getAttribute('data-testid'))).toEqual([
      'item-one',
      'item-two',
      'item-three',
    ]);
    expect(items.every((el) => el.tabIndex === -1)).toBe(true);
    expect(items[0]!.textContent?.trim()).toBe('Use in this chat only (not saved)');
  });

  it('gives every instance its own ids', () => {
    const other = TestBed.createComponent(ChatInputMenuComponent);
    other.componentRef.setInput('items', ITEMS);
    other.detectChanges();
    const otherPanel = (other.nativeElement as HTMLElement).querySelector('[role="menu"]')!;
    expect(otherPanel.id).not.toBe(panel().id);
    other.destroy();
  });

  it('opens on click and focuses the first item', async () => {
    await openByClick();
    expect(panel().hidden).toBe(false);
    expect(trigger().getAttribute('aria-expanded')).toBe('true');
    expect(document.activeElement).toBe(item('one'));
  });

  it('closes when the trigger is clicked again', async () => {
    await openByClick();
    trigger().click();
    await render();
    expect(panel().hidden).toBe(true);
    expect(trigger().getAttribute('aria-expanded')).toBe('false');
  });

  it('opens on ArrowDown with the first item focused', async () => {
    trigger().focus();
    const event = key(trigger(), 'ArrowDown');
    await render();
    expect(event.defaultPrevented).toBe(true);
    expect(panel().hidden).toBe(false);
    expect(document.activeElement).toBe(item('one'));
  });

  it('opens on ArrowUp with the last item focused', async () => {
    trigger().focus();
    key(trigger(), 'ArrowUp');
    await render();
    expect(panel().hidden).toBe(false);
    expect(document.activeElement).toBe(item('three'));
  });

  it('moves with the arrows and wraps at both ends', async () => {
    await openByClick();
    key(item('one'), 'ArrowDown');
    expect(document.activeElement).toBe(item('two'));
    key(item('two'), 'ArrowDown');
    expect(document.activeElement).toBe(item('three'));
    key(item('three'), 'ArrowDown');
    expect(document.activeElement).toBe(item('one'));
    key(item('one'), 'ArrowUp');
    expect(document.activeElement).toBe(item('three'));
    key(item('three'), 'ArrowUp');
    expect(document.activeElement).toBe(item('two'));
  });

  it('jumps to the first and last item with Home and End', async () => {
    await openByClick();
    key(item('one'), 'End');
    expect(document.activeElement).toBe(item('three'));
    key(item('three'), 'Home');
    expect(document.activeElement).toBe(item('one'));
  });

  it('closes on Escape and returns focus to the trigger', async () => {
    await openByClick();
    const event = key(item('two'), 'Escape');
    await render();
    expect(event.defaultPrevented).toBe(true);
    expect(panel().hidden).toBe(true);
    expect(document.activeElement).toBe(trigger());
  });

  it('closes on Tab without preventing the default', async () => {
    await openByClick();
    const event = key(item('one'), 'Tab');
    await render();
    expect(event.defaultPrevented).toBe(false);
    expect(panel().hidden).toBe(true);
  });

  it('closes on a pointer press outside, not inside', async () => {
    await openByClick();
    item('two').dispatchEvent(new Event('pointerdown', { bubbles: true }));
    await render();
    expect(panel().hidden).toBe(false);

    outside.dispatchEvent(new Event('pointerdown', { bubbles: true }));
    await render();
    expect(panel().hidden).toBe(true);
  });

  it('closes when focus moves outside, not between its own controls', async () => {
    await openByClick();
    item('one').dispatchEvent(
      new FocusEvent('focusout', { bubbles: true, relatedTarget: trigger() }),
    );
    await render();
    expect(panel().hidden).toBe(false);

    item('one').dispatchEvent(
      new FocusEvent('focusout', { bubbles: true, relatedTarget: outside }),
    );
    await render();
    expect(panel().hidden).toBe(true);
  });

  it('closes, focuses the trigger and emits the id synchronously on a pick', async () => {
    const picked: string[] = [];
    const focusAtPick: (Element | null)[] = [];
    fixture.componentInstance.itemPick.subscribe((id) => {
      picked.push(id);
      focusAtPick.push(document.activeElement);
    });
    await openByClick();

    item('two').click();

    // Everything has happened before any render or timer ran.
    expect(picked).toEqual(['two']);
    expect(focusAtPick).toEqual([trigger()]);
    await render();
    expect(panel().hidden).toBe(true);
    expect(document.activeElement).toBe(trigger());
  });

  it('closes an open menu when it becomes disabled, and does not open while disabled', async () => {
    await openByClick();
    fixture.componentRef.setInput('disabled', true);
    await render();
    expect(panel().hidden).toBe(true);
    expect(trigger().disabled).toBe(true);

    trigger().click();
    await render();
    expect(panel().hidden).toBe(true);
  });
  describe('items with parameters and unavailable items', () => {
    async function withItems(items: ChatInputMenuItem[]): Promise<string[]> {
      fixture.componentRef.setInput('items', items);
      await render();
      const picked: string[] = [];
      fixture.componentInstance.itemPick.subscribe((id) => picked.push(id));
      return picked;
    }

    it('fills the label parameters', async () => {
      await withItems([
        {
          id: 'p',
          labelKey: 'chat.input.addToProject',
          labelParams: { name: 'Contracts' },
          icon: 'project',
          testId: 'item-p',
        },
      ]);
      expect(item('p').textContent?.trim()).toBe('Add to project Contracts (only you)');
    });

    it('announces an unavailable item as disabled, keeps the menu open and picks nothing', async () => {
      const picked = await withItems([
        {
          id: 'p',
          labelKey: 'chat.input.addToProjectNone',
          icon: 'project',
          disabled: true,
          testId: 'item-p',
        },
      ]);
      await openByClick();
      expect(item('p').getAttribute('aria-disabled')).toBe('true');
      item('p').click();
      await render();
      expect(picked).toEqual([]);
      expect(panel().hidden).toBe(false);
    });
  });
});
