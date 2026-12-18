/** Tests for isRepeatQuestion (#420): a repeated question gets an answer without history. */

import {
  isRepeatQuestion,
  REPEAT_QUESTION_MIN_OVERLAP,
  REPEAT_QUESTION_MIN_WORDS,
} from './repeat-question';

describe('isRepeatQuestion', () => {
  it('takes the same question, whatever its case, punctuation, spacing or word order', () => {
    const q = 'What is the notice period of the cleaning contract?';
    expect(isRepeatQuestion(q, q)).toBe(true);
    expect(isRepeatQuestion('what is the NOTICE period of the cleaning contract', q)).toBe(true);
    expect(isRepeatQuestion('  What is the notice period of the cleaning contract?!  ', q)).toBe(
      true,
    );
    expect(isRepeatQuestion('Of the cleaning contract, what is the notice period?', q)).toBe(true);
    expect(
      isRepeatQuestion(
        'Wat is de opzegtermijn van het schoonmaakcontract?',
        'wat is de opzegtermijn van het schoonmaakcontract',
      ),
    ).toBe(true);
  });

  it('takes a near-repeat: one changed word in a long question', () => {
    expect(
      isRepeatQuestion(
        'What is the notice period of the cleaning contract with Example Facilities now?',
        'What is the notice period of the cleaning contract with Example Facilities?',
      ),
    ).toBe(true);
  });

  it('leaves a follow-up and a question about something else alone', () => {
    expect(
      isRepeatQuestion(
        'How many invoices are there in 2024?',
        'How many invoices are there in 2023?',
      ),
    ).toBe(false);
    expect(
      isRepeatQuestion(
        'Who approves a leave request?',
        'What is the notice period of the contract?',
      ),
    ).toBe(false);
  });

  it('never takes a short question, which leans on the history', () => {
    expect(REPEAT_QUESTION_MIN_WORDS).toBeGreaterThan(3);
    expect(isRepeatQuestion('And in 2020?', 'And in 2020?')).toBe(false);
    expect(isRepeatQuestion('Why?', 'Why?')).toBe(false);
  });

  it('is false without a previous question or words', () => {
    expect(isRepeatQuestion('What is the notice period?', undefined)).toBe(false);
    expect(isRepeatQuestion('What is the notice period?', '?!')).toBe(false);
    expect(REPEAT_QUESTION_MIN_OVERLAP).toBeGreaterThan(0.5);
  });
});
