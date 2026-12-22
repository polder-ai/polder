/** `MascotService`: this browser's choice about the cow, kept in localStorage. */

import { TestBed } from '@angular/core/testing';

import { MASCOT_STORAGE_KEY, MascotService } from './mascot.service';

describe('MascotService', () => {
  beforeEach(() => localStorage.removeItem(MASCOT_STORAGE_KEY));
  afterEach(() => {
    vi.restoreAllMocks();
    localStorage.removeItem(MASCOT_STORAGE_KEY);
  });

  it('shows the cow until the user hides her, and remembers that', () => {
    const mascot = TestBed.inject(MascotService);
    expect(mascot.shown()).toBe(true);
    mascot.toggle();
    expect(mascot.shown()).toBe(false);
    expect(localStorage.getItem('polder.mascot')).toBe('off');

    TestBed.resetTestingModule();
    const later = TestBed.inject(MascotService);
    expect(later.shown()).toBe(false);
    later.toggle();
    expect(localStorage.getItem('polder.mascot')).toBe('on');
  });

  it('works for this page load when storage is blocked', () => {
    const blocked = (): never => {
      throw new DOMException('blocked', 'SecurityError');
    };
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(blocked);
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(blocked);
    const mascot = TestBed.inject(MascotService);
    expect(mascot.shown()).toBe(true);
    mascot.set(false);
    expect(mascot.shown()).toBe(false);
  });
});
