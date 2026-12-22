/** `translateLiteral`: values that are not ours go in as they are, whatever they contain. */

import { TestBed } from '@angular/core/testing';
import { TranslocoService } from '@jsverse/transloco';

import { translateLiteral } from './translate-literal';

describe('translateLiteral', () => {
  const which = (topic: string): string =>
    translateLiteral(TestBed.inject(TranslocoService), 'chat.start.questions.filesystem.which', {
      topic,
    });

  it('fills in a plain value', () => {
    expect(which('leave')).toBe('Which documents are about leave?');
  });

  it.each([
    ['a placeholder', '{{ topic }}'],
    ['another translation', '{{ common.yes }}'],
    ['markup', '<img src=x onerror=alert(1)>'],
    ['replacement patterns', "$& $1 $' $$"],
    ['its own marks', 'a\uE0000\uE001b'],
  ])('keeps %s as text', (_label, topic) => {
    expect(which(topic)).toBe(`Which documents are about ${topic}?`);
  });

  it('fills in several values without mixing them up', () => {
    const text = translateLiteral(
      TestBed.inject(TranslocoService),
      'chat.start.questions.filesystem.period',
      { topic: '{{ period }}', period: 'this month' },
    );
    expect(text).toBe('What do the documents from this month say about {{ period }}?');
  });
});
