/**
 * Unit tests for `DocumentToolResultComponent`: a generic card driven by the
 * tool's result description, for any tool.
 */

import { ComponentFixture, TestBed } from '@angular/core/testing';
import type { DocumentToolResult, DocumentToolResultField } from '@polder-ai/shared-types';

import { DocumentToolResultComponent } from './document-tool-result.component';

function makeResult(overrides: Partial<DocumentToolResult> = {}): DocumentToolResult {
  return {
    toolId: 'pdf-origin',
    bestConfidence: 0.9,
    extractionVersion: 1,
    evidence: [
      { page: 1, confidence: 0.9, snippet: 'Country of origin: Germany' },
      { page: 2, confidence: 0.5, snippet: 'NL postal code 1234 AB' },
    ],
    payload: {
      originCountries: ['DE'],
      dispatchCountries: ['NL'],
    },
    ...overrides,
  };
}

const ORIGIN_FIELDS: DocumentToolResultField[] = [
  { key: 'originCountries', label: 'Country of origin', kind: 'countries' },
  { key: 'dispatchCountries', label: 'Country of dispatch', kind: 'countries' },
];

const INFO_FIELDS: DocumentToolResultField[] = [
  { key: 'title', label: 'Title', kind: 'text' },
  { key: 'author', label: 'Author', kind: 'text' },
  { key: 'pageCount', label: 'Pages', kind: 'number' },
  { key: 'created', label: 'Created', kind: 'date' },
  { key: 'hasTextLayer', label: 'Text layer', kind: 'boolean' },
  { key: 'wordCount', label: 'Words', kind: 'number' },
];

const INFO_RESULT = makeResult({
  toolId: 'pdf-info',
  bestConfidence: 1,
  evidence: [],
  payload: {
    title: 'Quarterly <b>report</b>',
    author: null,
    pageCount: 12,
    created: '2024-01-02',
    hasTextLayer: false,
    wordCount: 12345,
  },
});

describe('DocumentToolResultComponent', () => {
  let fixture: ComponentFixture<DocumentToolResultComponent>;

  beforeEach(async () => {
    await TestBed.configureTestingModule({
      imports: [DocumentToolResultComponent],
    }).compileComponents();
    fixture = TestBed.createComponent(DocumentToolResultComponent);
  });

  function el(): HTMLElement {
    return fixture.nativeElement as HTMLElement;
  }

  function section(key: string): HTMLElement {
    const found = el().querySelector<HTMLElement>(`[data-testid="doc-tool-field-${key}"]`);
    expect(found, `section ${key}`).toBeTruthy();
    return found!;
  }

  it('renders countries fields as chips with names in the UI language', () => {
    fixture.componentRef.setInput('result', makeResult());
    fixture.componentRef.setInput('fields', ORIGIN_FIELDS);
    fixture.componentRef.setInput('toolLabel', 'Determine countries');
    fixture.componentRef.setInput('fileName', 'invoice.pdf');
    fixture.detectChanges();

    const origin = section('originCountries');
    expect(origin.querySelector('h3')!.textContent).toContain('Country of origin');
    const originChips = origin.querySelectorAll('[data-testid="doc-tool-chip"]');
    expect(originChips.length).toBe(1);
    expect(originChips[0]!.textContent).toContain('Germany');
    expect(originChips[0]!.textContent).toContain('DE');
    expect(originChips[0]!.getAttribute('aria-label')).toBe('Germany');

    const dispatchChips = section('dispatchCountries').querySelectorAll(
      '[data-testid="doc-tool-chip"]',
    );
    expect(dispatchChips.length).toBe(1);
    expect(dispatchChips[0]!.textContent).toContain('Netherlands');
  });

  it('renders text, number, date and boolean fields in the described order', () => {
    fixture.componentRef.setInput('result', INFO_RESULT);
    fixture.componentRef.setInput('fields', INFO_FIELDS);
    fixture.detectChanges();

    const titles = [...el().querySelectorAll('.section-title')].map((h) => h.textContent?.trim());
    expect(titles).toEqual(['Title', 'Author', 'Pages', 'Created', 'Text layer', 'Words']);

    // Document data is text, never markup.
    expect(section('title').textContent).toContain('Quarterly <b>report</b>');
    expect(section('title').querySelector('b')).toBeNull();
    expect(section('author').textContent).toContain('Not found in this document.');
    expect(section('pageCount').textContent).toContain('12');
    expect(section('created').textContent).toContain('2024');
    expect(section('created').textContent).not.toContain('2024-01-02');
    expect(section('hasTextLayer').textContent).toContain('No');
    expect(section('wordCount').textContent).toContain('12,345');
  });

  it('renders a table field with its columns', () => {
    fixture.componentRef.setInput(
      'result',
      makeResult({
        toolId: 'demo-table',
        payload: {
          lines: [
            { name: 'Flour', amount: 2500, organic: true },
            { name: 'Salt', amount: null },
          ],
        },
      }),
    );
    fixture.componentRef.setInput('fields', [
      {
        key: 'lines',
        label: 'Lines',
        kind: 'table',
        columns: [
          { key: 'name', label: 'Name', kind: 'text' },
          { key: 'amount', label: 'Amount', kind: 'number' },
          { key: 'organic', label: 'Organic', kind: 'boolean' },
        ],
      },
    ] satisfies DocumentToolResultField[]);
    fixture.detectChanges();

    const table = section('lines').querySelector('[data-testid="doc-tool-table"]')!;
    expect([...table.querySelectorAll('th')].map((th) => th.textContent?.trim())).toEqual([
      'Name',
      'Amount',
      'Organic',
    ]);
    const rows = [...table.querySelectorAll('tbody tr')].map((tr) =>
      [...tr.querySelectorAll('td')].map((td) => td.textContent?.trim()),
    );
    expect(rows).toEqual([
      ['Flour', '2,500', 'Yes'],
      ['Salt', '', ''],
    ]);
  });

  it('shows a value of an unknown kind as text', () => {
    fixture.componentRef.setInput('result', makeResult({ payload: { score: 'A+' } }));
    fixture.componentRef.setInput('fields', [
      { key: 'score', label: 'Score', kind: 'gauge' as DocumentToolResultField['kind'] },
    ]);
    fixture.detectChanges();
    expect(section('score').textContent).toContain('A+');
  });

  it('guesses the fields from the payload when there is no description', () => {
    fixture.componentRef.setInput(
      'result',
      makeResult({ payload: { pages: 3, tags: ['a', 'b'], scanned: true } }),
    );
    fixture.detectChanges();
    expect(section('pages').textContent).toContain('3');
    expect(section('tags').querySelectorAll('[data-testid="doc-tool-chip"]').length).toBe(2);
    expect(section('scanned').textContent).toContain('Yes');
  });

  it('says so when the tool returned nothing', () => {
    fixture.componentRef.setInput('result', makeResult({ payload: {} }));
    fixture.detectChanges();
    expect(el().textContent).toContain('This tool returned no results.');
  });

  it('shows the low-confidence badge when bestConfidence < 0.6', () => {
    fixture.componentRef.setInput('result', makeResult({ bestConfidence: 0.4 }));
    fixture.detectChanges();
    expect(el().querySelector('[data-testid="doc-tool-low-confidence"]')).toBeTruthy();
  });

  it('hides the low-confidence badge when bestConfidence >= 0.6', () => {
    fixture.componentRef.setInput('result', makeResult({ bestConfidence: 0.9 }));
    fixture.detectChanges();
    expect(el().querySelector('[data-testid="doc-tool-low-confidence"]')).toBeFalsy();
  });

  it('renders the evidence section collapsed by default and toggles on click', () => {
    fixture.componentRef.setInput('result', makeResult());
    fixture.detectChanges();

    expect(el().querySelector('[data-testid="doc-tool-evidence-list"]')).toBeFalsy();
    const toggle = el().querySelector(
      '[data-testid="doc-tool-evidence-toggle"]',
    ) as HTMLButtonElement;
    expect(toggle.getAttribute('aria-expanded')).toBe('false');

    toggle.click();
    fixture.detectChanges();
    expect(toggle.getAttribute('aria-expanded')).toBe('true');
    expect(el().querySelector('[data-testid="doc-tool-evidence-list"]')).toBeTruthy();
  });

  it('leaves out the evidence section when there is no evidence', () => {
    fixture.componentRef.setInput('result', INFO_RESULT);
    fixture.componentRef.setInput('fields', INFO_FIELDS);
    fixture.detectChanges();
    expect(el().querySelector('[data-testid="doc-tool-evidence-toggle"]')).toBeNull();
  });
});
