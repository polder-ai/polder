/** The filter line above an answer's sources (#479), as a reader sees it in both languages. */

import { TestBed } from '@angular/core/testing';
import { TranslocoService } from '@jsverse/transloco';
import type { QuestionFilter } from '@polder-ai/shared-types';

import type { AppLang } from '../i18n/i18n.config';
import { translateText } from '../i18n/i18n-text.pipe';
import { questionFilterText } from './question-filter.util';

function line(lang: AppLang, filter: Partial<QuestionFilter>): string {
  const i18n = TestBed.inject(TranslocoService);
  i18n.load(lang).subscribe();
  i18n.setActiveLang(lang);
  return translateText(
    i18n,
    questionFilterText(
      {
        source: 'filesystem',
        applied: true,
        dateFrom: null,
        dateTo: null,
        fileTypes: [],
        ...filter,
      },
      lang,
      [{ id: 'team-wiki', displayName: 'Team wiki' }],
    ),
  );
}

describe('questionFilterText', () => {
  it.each<[Partial<QuestionFilter>, string, string]>([
    [
      { fileTypes: ['pdf'], dateFrom: '2024-01-01', dateTo: '2024-12-31' },
      'Documents: only PDF files from 2024',
      'Documenten: alleen PDF-bestanden uit 2024',
    ],
    [
      { fileTypes: ['doc', 'docx'] },
      'Documents: only DOC and DOCX files',
      'Documenten: alleen DOC- en DOCX-bestanden',
    ],
    [
      { dateFrom: '2022-01-01', dateTo: '2024-12-31' },
      'Documents: only files from 2022 to 2024',
      'Documenten: alleen bestanden van 2022 tot en met 2024',
    ],
    [
      { dateFrom: '2024-02-01', dateTo: '2024-02-29' },
      'Documents: only files from February 2024',
      'Documenten: alleen bestanden uit februari 2024',
    ],
    [
      { dateFrom: '2024-02-01', dateTo: '2024-02-28' },
      'Documents: only files from February 1, 2024 to February 28, 2024',
      'Documenten: alleen bestanden van 1 februari 2024 tot en met 28 februari 2024',
    ],
    [
      { dateFrom: '2024-03-01' },
      'Documents: only files from March 1, 2024 or later',
      'Documenten: alleen bestanden vanaf 1 maart 2024',
    ],
    [
      { dateTo: '2019-12-31' },
      'Documents: only files from December 31, 2019 or earlier',
      'Documenten: alleen bestanden tot en met 31 december 2019',
    ],
    [
      { source: 'team-wiki', applied: false, fileTypes: ['pdf'] },
      'Team wiki: no match for PDF files, so everything was searched',
      'Team wiki: niets gevonden voor PDF-bestanden, dus alles is doorzocht',
    ],
  ])('%j', (filter, en, nl) => {
    expect(line('en', filter)).toBe(en);
    expect(line('nl', filter)).toBe(nl);
  });
});
