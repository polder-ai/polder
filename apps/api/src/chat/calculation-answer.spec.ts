/**
 * The Markdown answer of a calculation (#319): the explanation with its document placeholders
 * filled in, or the template list (where the lowest and highest are, "from X to Y"), the notes
 * on a change left out, the table with one cited row per used document, "Used 12 of 13
 * documents. Not used: …" with every reason in en and nl, the refusal sentences, the snippets
 * that hold the excerpts, and the escaping of everything that comes from a document or a model.
 */

import { CALCULATION_REFUSALS, type CalculationRefusal } from '@polder-ai/shared-types';

import { CALCULATION_TEXTS } from '../common/answer-texts';
import type { AgentCalculationResult, AgentCalculationRow } from '../projects/projects.client';
import type { CalculationTarget } from '../projects/projects.service';

import {
  buildCalculationAnswer,
  explanationText,
  formatDecimal,
  markdownText,
} from './calculation-answer';

const PID = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';

/** The note that ends every calculation answer, as it must read. */
const NOTES = {
  en:
    '*Calculations are a first version and the result can be incomplete: not every layout can ' +
    'be read yet (for example PDF tables with several numbers on a line), and a selection of ' +
    'periods relies on the periods and dates in the document names. Check the figures against ' +
    'the sources.*',
  nl:
    '*Rekenen is een eerste versie en de uitkomst kan onvolledig zijn: nog niet elke opmaak kan ' +
    'worden gelezen (bijvoorbeeld pdf-tabellen met meerdere getallen op een regel) en een ' +
    'keuze van perioden gaat uit van de perioden en datums in de namen van de documenten. ' +
    'Controleer de getallen in de bronnen.*',
} as const;

/** The id of synthetic document `i` (1 to 13). */
const doc = (i: number): string => `00000000-0000-4000-8000-${String(i).padStart(12, '0')}`;

/** 13 synthetic four-weekly price lists, period 13 without a value. */
function thirteen(): { targets: CalculationTarget[]; rows: AgentCalculationRow[] } {
  const targets: CalculationTarget[] = [];
  const rows: AgentCalculationRow[] = [];
  for (let i = 1; i <= 13; i += 1) {
    const id = doc(i);
    targets.push({ id, name: `period-${String(i).padStart(2, '0')}.xlsx` });
    rows.push(
      i === 13
        ? {
            documentId: id,
            status: 'not_found',
            value: null,
            unit: null,
            currency: null,
            excerpt: null,
          }
        : {
            documentId: id,
            status: 'used',
            value: `0.2${String(i).padStart(2, '0')}`,
            unit: 'kg',
            currency: 'EUR',
            excerpt: `Example grain A ... 0,2${String(i).padStart(2, '0')}`,
          },
    );
  }
  return { targets, rows };
}

function result(over: Partial<AgentCalculationResult> = {}): AgentCalculationResult {
  const { rows } = thirteen();
  return {
    request: {
      item: 'Example grain A',
      measure: 'price per kg',
      operations: ['average', 'change'],
    },
    rows,
    results: [
      { operation: 'average', value: '0.2065', display: '0.2065' },
      {
        operation: 'change',
        value: '0.011',
        display: '+0.011',
        percent: '5.4',
        percentDisplay: '+5.4',
        fromDocumentId: doc(1),
        toDocumentId: doc(12),
      },
    ],
    notes: [],
    currency: 'EUR',
    unit: 'kg',
    documentsUsed: 12,
    documentsTotal: 13,
    explanation: null,
    refusal: null,
    ...over,
  };
}

describe('buildCalculationAnswer', () => {
  it('writes the figures, a cited table row per used document, and "Used 12 of 13"', () => {
    const { targets } = thirteen();
    const answer = buildCalculationAnswer(result(), targets, PID, 'en');

    const [heading, incomplete, table, coverage, note] = answer.text.split('\n\n');
    expect(heading).toBe(
      [
        'Calculated for Example grain A:',
        '- Average: **€ 0.2065 / kg**',
        '- Change from period-01.xlsx to period-12.xlsx: **+€ 0.011 / kg** (+5.4%)',
      ].join('\n'),
    );
    const lines = table.split('\n');
    expect(lines.slice(0, 3)).toEqual([
      '| Document | Value | Source |',
      '|---|---|---|',
      '| period-01.xlsx | € 0.201 / kg | [prj-0-0] |',
    ]);
    expect(lines).toHaveLength(2 + 12);
    expect(lines.at(-1)).toBe('| period-12.xlsx | € 0.212 / kg | [prj-11-0] |');
    expect(incomplete).toBe(
      '**This result is incomplete: 1 of 13 documents is not counted (see below).**',
    );
    expect(coverage).toBe('Used 12 of 13 documents. Not used: period-13.xlsx (no value found).');
    expect(note).toBe(NOTES.en);

    // One project snippet per row, holding the excerpt, cited where its marker stands.
    expect(answer.snippets).toHaveLength(12);
    expect(answer.snippets[0]).toEqual({
      id: 'prj-0-0',
      source: 'project',
      title: 'period-01.xlsx',
      url: '',
      score: 1,
      text: 'Example grain A ... 0,201',
      metadata: { projectId: PID, documentId: targets[0].id },
    });
    expect(answer.text).not.toContain('Example grain A ... 0,201');
    for (const citation of answer.citations) {
      expect(citation.positions).toHaveLength(1);
      expect(answer.text.slice(citation.positions[0])).toMatch(
        new RegExp(`^\\[${citation.snippetId}\\]`),
      );
    }
    expect(answer.citations.map((c) => c.snippetId)).toEqual(answer.snippets.map((s) => s.id));

    expect(answer.summary).toMatchObject({
      item: 'Example grain A',
      operations: ['average', 'change'],
      documentsUsed: 12,
      documentsTotal: 13,
      currency: 'EUR',
      unit: 'kg',
    });
    expect(answer.summary.refusal).toBeUndefined();
    expect(answer.summary.rows[0]).toEqual({
      documentId: targets[0].id,
      status: 'used',
      value: '0.201',
      snippetId: 'prj-0-0',
    });
    expect(answer.summary.rows[12]).toEqual({ documentId: targets[12].id, status: 'not_found' });
    expect(answer.summary.results[1]).toEqual({
      operation: 'change',
      value: '0.011',
      display: '+0.011',
      percent: '5.4',
      fromDocumentId: doc(1),
      toDocumentId: doc(12),
    });
    expect(answer.summary.notes).toEqual([]);
  });

  it('writes Dutch texts and separators for language nl', () => {
    const { targets } = thirteen();
    const base = result();
    const answer = buildCalculationAnswer(
      result({
        results: [
          { ...base.results[0], display: '0,2065' },
          { ...base.results[1], display: '+0,011', percentDisplay: '+5,4' },
        ],
      }),
      targets,
      PID,
      'nl',
    );
    expect(answer.text).toContain('Berekend voor Example grain A:');
    expect(answer.text).toContain('- Gemiddelde: **€ 0,2065 / kg**');
    expect(answer.text).toContain(
      '- Verandering van period-01.xlsx tot period-12.xlsx: **+€ 0,011 / kg** (+5,4%)',
    );
    expect(answer.text).toContain('| Document | Waarde | Bron |');
    expect(answer.text).toContain('| period-01.xlsx | € 0,201 / kg | [prj-0-0] |');
    expect(answer.text.split('\n\n')[1]).toBe(
      '**Deze uitkomst is onvolledig: 1 van de 13 documenten telt niet mee (zie hieronder).**',
    );
    expect(
      answer.text.endsWith(
        '12 van 13 documenten gebruikt. Niet gebruikt: period-13.xlsx (geen waarde gevonden).' +
          `\n\n${NOTES.nl}`,
      ),
    ).toBe(true);
  });

  it("adds the agent's explanation after the figures, without citation markers or HTML", () => {
    const { targets } = thirteen();
    const answer = buildCalculationAnswer(
      result({
        explanation:
          'The average price was **€ 0.2065** [prj-3-0] [7] <img src=x onerror=alert(1)> [note].',
      }),
      targets,
      PID,
      'en',
    );
    const [figures, , explanation] = answer.text.split('\n\n');
    expect(figures.split('\n')[1]).toBe('- Average: **€ 0.2065 / kg**');
    expect(explanation).toBe(
      'The average price was **€ 0.2065**   &lt;img src=x onerror=alert(1)> [note].',
    );
    // Only the table cites: one position per snippet.
    expect(answer.citations.every((c) => c.positions.length === 1)).toBe(true);
  });

  it('keeps the figures written by code when the explanation swaps them', () => {
    const { targets } = thirteen();
    const answer = buildCalculationAnswer(
      result({
        request: { item: 'Example grain A', measure: null, operations: ['average', 'min', 'max'] },
        results: [
          { operation: 'average', value: '0.25', display: '0.25' },
          { operation: 'min', value: '0.20', display: '0.20', documentIds: [doc(1)] },
          { operation: 'max', value: '0.30', display: '0.30', documentIds: [doc(2)] },
        ],
        // Every number is one of the figures, but average and highest are swapped.
        explanation: 'The average was 0.30, the lowest 0.20 and the highest 0.25.',
      }),
      targets,
      PID,
      'en',
    );
    const [figures, , explanation] = answer.text.split('\n\n');
    expect(figures).toBe(
      [
        'Calculated for Example grain A:',
        '- Average: **€ 0.25 / kg**',
        '- Lowest: **€ 0.20 / kg** (period-01.xlsx)',
        '- Highest: **€ 0.30 / kg** (period-02.xlsx)',
      ].join('\n'),
    );
    expect(explanation).toBe('The average was 0.30, the lowest 0.20 and the highest 0.25.');
  });

  it('escapes display names, units and currencies, so a name can neither break the table nor cite', () => {
    const id = '00000000-0000-4000-8000-000000000001';
    const missing = '00000000-0000-4000-8000-000000000002';
    const answer = buildCalculationAnswer(
      result({
        request: { item: 'grain | [prj-9-0]', measure: null, operations: ['sum'] },
        currency: null,
        unit: null,
        rows: [
          {
            documentId: id,
            status: 'used',
            value: '1234567.5',
            unit: 'k|g',
            currency: 'X`Y',
            excerpt: null,
          },
          {
            documentId: missing,
            status: 'unreadable',
            value: null,
            unit: null,
            currency: null,
            excerpt: null,
          },
        ],
        results: [{ operation: 'sum', value: '1234567.5', display: '1,234,567.5 | x' }],
      }),
      [
        { id, name: 'a|b [prj-0-0] `c` <d> \\e\nf_g*h https://example.com/x' },
        { id: missing, name: 'www.example.com list.xlsx' },
      ],
      PID,
      'en',
    );
    const lines = answer.text.split('\n');
    expect(answer.text).toContain('Calculated for grain \\| \\[prj-9-0\\]:');
    expect(answer.text).toContain('- Total: **1,234,567.5 \\| x**');
    const row = lines.find((l) => l.startsWith('| a'));
    expect(row).toBe(
      '| a\\|b \\[prj-0-0\\] \\`c\\` &lt;d> \\\\e f\\_g\\*h https\\://example.com/x | ' +
        'X\\`Y 1,234,567.5 / k\\|g | [prj-0-0] |',
    );
    // The table keeps three columns: the only unescaped pipes are the four of the row.
    expect(row?.replace(/\\\|/g, '').split('|')).toHaveLength(5);
    expect(answer.text).toContain('Not used: www\\.example.com list.xlsx (could not be read).');
    // The single real citation sits on the real marker, not on the escaped one in the name.
    expect(answer.citations).toEqual([
      { snippetId: 'prj-0-0', positions: [answer.text.lastIndexOf('[prj-0-0]')] },
    ]);
    expect(answer.snippets[0].text).toBe('X`Y 1,234,567.5 / k|g');
  });

  it('counts a document the agent left out as not read, and ignores rows of other documents', () => {
    const { targets, rows } = thirteen();
    const answer = buildCalculationAnswer(
      result({
        rows: [
          ...rows.slice(1),
          { ...rows[0], documentId: 'ffffffff-ffff-4fff-8fff-ffffffffffff' },
        ],
      }),
      targets,
      PID,
      'en',
    );
    expect(answer.summary.documentsUsed).toBe(11);
    expect(answer.text).toContain(
      'Used 11 of 13 documents. Not used: period-01.xlsx (could not be read), ' +
        'period-13.xlsx (no value found).',
    );
    expect(answer.summary.rows.map((r) => r.documentId)).toEqual(targets.map((t) => t.id));
  });

  it.each([
    ['en', 2, '**This result is incomplete: 2 of 13 documents are not counted (see below).**'],
    [
      'nl',
      2,
      '**Deze uitkomst is onvolledig: 2 van de 13 documenten tellen niet mee (zie hieronder).**',
    ],
    ['en', 1, '**This result is incomplete: 1 of 13 documents is not counted (see below).**'],
    [
      'nl',
      1,
      '**Deze uitkomst is onvolledig: 1 van de 13 documenten telt niet mee (zie hieronder).**',
    ],
  ] as const)(
    'says in %s directly under the figures that %i documents are not counted',
    (language, missing, line) => {
      const { targets, rows } = thirteen();
      // Period 13 has no value already.
      const changed: AgentCalculationRow[] = rows.map((row, i) =>
        i < missing - 1 ? { ...row, status: 'ambiguous', value: null, excerpt: null } : row,
      );
      const answer = buildCalculationAnswer(result({ rows: changed }), targets, PID, language);
      const [figures, incomplete] = answer.text.split('\n\n');
      expect(figures.startsWith(CALCULATION_TEXTS[language].heading.slice(0, 10))).toBe(true);
      expect(incomplete).toBe(line);
    },
  );

  it.each(['en', 'nl'] as const)(
    'has no incomplete line in %s when every document is counted, but keeps the note',
    (language) => {
      const { targets, rows } = thirteen();
      const all: AgentCalculationRow[] = rows.map((row) => ({
        ...row,
        status: 'used',
        value: row.value ?? '0.213',
      }));
      const answer = buildCalculationAnswer(result({ rows: all }), targets, PID, language);
      expect(answer.text).not.toMatch(/This result is incomplete|Deze uitkomst is onvolledig/);
      expect(answer.text.endsWith(`\n\n${NOTES[language]}`)).toBe(true);
    },
  );

  it.each(CALCULATION_REFUSALS.map((r) => [r]))(
    'refusal %s: one sentence and the note in en and nl, no table, no snippets',
    (refusal: CalculationRefusal) => {
      const { targets } = thirteen();
      for (const language of ['en', 'nl'] as const) {
        const answer = buildCalculationAnswer(
          result({ refusal, results: [] }),
          targets,
          PID,
          language,
        );
        expect(answer.text).not.toContain('|');
        expect(answer.text).not.toMatch(/\{\w+\}/);
        expect(answer.snippets).toEqual([]);
        expect(answer.citations).toEqual([]);
        expect(answer.summary.refusal).toBe(refusal);
        expect(answer.summary.results).toEqual([]);
        expect(answer.summary.documentsUsed).toBe(0);
        expect(answer.text.length).toBeGreaterThan(20);
        expect(
          answer.text.startsWith(CALCULATION_TEXTS[language].refusals[refusal].slice(0, 10)),
        ).toBe(true);
        const paragraphs = answer.text.split('\n\n');
        expect(paragraphs).toHaveLength(2);
        expect(paragraphs[1]).toBe(NOTES[language]);
      }
    },
  );

  it('names where the lowest and highest values are, at most three names per line', () => {
    const { targets } = thirteen();
    const answer = buildCalculationAnswer(
      result({
        request: { item: 'Example grain A', measure: null, operations: ['min', 'max'] },
        results: [
          { operation: 'min', value: '0.201', display: '0.201', documentIds: [doc(1)] },
          {
            operation: 'max',
            value: '0.212',
            display: '0.212',
            documentIds: [doc(8), doc(9), doc(10), doc(11), doc(12)],
          },
        ],
      }),
      targets,
      PID,
      'en',
    );
    expect(answer.text.split('\n\n')[0]).toBe(
      [
        'Calculated for Example grain A:',
        '- Lowest: **€ 0.201 / kg** (period-01.xlsx)',
        '- Highest: **€ 0.212 / kg** (period-08.xlsx, period-09.xlsx, period-10.xlsx and 2 more)',
      ].join('\n'),
    );
    expect(answer.summary.results[1].documentIds).toHaveLength(5);
  });

  it("fills the explanation's placeholders with escaped display names the agent never saw", () => {
    const { targets } = thirteen();
    targets[0] = { ...targets[0], name: 'P1 *draft* [prj-5-0].xlsx' };
    const answer = buildCalculationAnswer(
      result({
        explanation: 'The price rose by **€ 0.011** from {first_document} to {last_document}.',
      }),
      targets,
      PID,
      'en',
    );
    const [figures, , explanation] = answer.text.split('\n\n');
    expect(figures.startsWith('Calculated for Example grain A:')).toBe(true);
    expect(explanation).toBe(
      'The price rose by **€ 0.011** from P1 \\*draft\\* \\[prj-5-0\\].xlsx to period-12.xlsx.',
    );
    expect(answer.citations.every((c) => c.positions.length === 1)).toBe(true);
  });

  it.each([
    ['a placeholder without its figure', 'The lowest was in {lowest_document}.'],
    ['an unknown placeholder', 'The value of {document_name} was used.'],
  ])('leaves the explanation out for %s', (_what, explanation) => {
    const { targets } = thirteen();
    const answer = buildCalculationAnswer(result({ explanation }), targets, PID, 'en');
    expect(answer.text).toBe(buildCalculationAnswer(result(), targets, PID, 'en').text);
    const [heading, first] = answer.text.split('\n');
    expect([heading, first.slice(0, 10)]).toEqual([
      'Calculated for Example grain A:',
      '- Average:',
    ]);
    expect(answer.text).not.toContain('{');
  });

  it('says why the change was left out, in en and nl', () => {
    const { targets } = thirteen();
    const over = {
      results: [result().results[0]],
      notes: ['change_order_unclear' as const],
    };
    const en = buildCalculationAnswer(result(over), targets, PID, 'en');
    expect(en.text.split('\n\n')[2]).toBe(CALCULATION_TEXTS.en.notes.change_order_unclear);
    expect(en.text).not.toContain('Change from');
    expect(en.summary.notes).toEqual(['change_order_unclear']);
    const nl = buildCalculationAnswer(result(over), targets, PID, 'nl');
    expect(nl.text).toContain('De verandering is niet berekend');
  });

  it('gives every reason a document was not used', () => {
    const { targets, rows } = thirteen();
    const statuses = [
      'ambiguous',
      'ambiguous_number',
      'currency_unknown',
      'unit_unknown',
      'scaled',
      'unsupported_type',
      'unreadable',
      'truncated',
      'not_ready',
    ] as const;
    const changed: AgentCalculationRow[] = rows.map((row, i) =>
      i < statuses.length
        ? { ...row, status: statuses[i], value: null, excerpt: null, unit: null, currency: null }
        : row,
    );
    for (const language of ['en', 'nl'] as const) {
      const answer = buildCalculationAnswer(result({ rows: changed }), targets, PID, language);
      for (const status of statuses) {
        expect(answer.text).toContain(`(${CALCULATION_TEXTS[language].reasons[status]})`);
      }
      expect(answer.summary.rows.slice(0, statuses.length).map((r) => r.status)).toEqual([
        ...statuses,
      ]);
    }
  });

  it('names the reason of a refusal clearly', () => {
    const { targets } = thirteen();
    expect(
      buildCalculationAnswer(result({ refusal: 'mixed_currency' }), targets, PID, 'en').text,
    ).toBe(
      'The documents give Example grain A in different currencies, so I did not calculate a ' +
        `result.\n\n${NOTES.en}`,
    );
    expect(buildCalculationAnswer(result({ refusal: 'mixed_unit' }), targets, PID, 'nl').text).toBe(
      'De documenten geven Example grain A in verschillende eenheden, dus ik heb geen uitkomst ' +
        `berekend.\n\n${NOTES.nl}`,
    );
    expect(
      buildCalculationAnswer(result({ refusal: 'no_values', request: null }), targets, PID, 'en')
        .text,
    ).toBe(`None of the 13 documents in this project gives a value for the item.\n\n${NOTES.en}`);
  });

  it('lists the documents with a figure that was left out when no document gave a value', () => {
    const targets: CalculationTarget[] = [
      { id: doc(1), name: 'prices-a.md' },
      { id: doc(2), name: 'prices-b.xlsx' },
      { id: doc(3), name: 'delivery.txt' },
      { id: doc(4), name: 'other.md' },
    ];
    const blank = { value: null, unit: null, currency: null, excerpt: null };
    const rows: AgentCalculationRow[] = [
      { documentId: doc(1), status: 'not_found', ...blank },
      { documentId: doc(2), status: 'unit_unknown', ...blank },
      { documentId: doc(3), status: 'ambiguous', ...blank },
      { documentId: doc(4), status: 'not_found', ...blank },
    ];
    const over = {
      refusal: 'no_values' as const,
      request: { item: 'oats', measure: null, operations: ['average' as const] },
      rows,
      results: [],
    };
    const en = buildCalculationAnswer(result(over), targets, PID, 'en');
    expect(en.text).toBe(
      'None of the 4 documents in this project gives a value for oats. Not used: ' +
        `prices-b.xlsx (${CALCULATION_TEXTS.en.reasons.unit_unknown}), ` +
        `delivery.txt (${CALCULATION_TEXTS.en.reasons.ambiguous}).\n\n${NOTES.en}`,
    );
    expect(en.text).not.toContain('prices-a');
    expect(en.text).not.toContain('other.md');
    const nl = buildCalculationAnswer(result(over), targets, PID, 'nl');
    expect(nl.text).toBe(
      'Geen van de 4 documenten in dit project geeft een waarde voor oats. Niet gebruikt: ' +
        `prices-b.xlsx (${CALCULATION_TEXTS.nl.reasons.unit_unknown}), ` +
        `delivery.txt (${CALCULATION_TEXTS.nl.reasons.ambiguous}).\n\n${NOTES.nl}`,
    );
    // Only not_found rows: nothing to add.
    const plain = buildCalculationAnswer(
      result({ ...over, rows: rows.map((r) => ({ ...r, status: 'not_found' as const })) }),
      targets,
      PID,
      'en',
    );
    expect(plain.text).toBe(
      `None of the 4 documents in this project gives a value for oats.\n\n${NOTES.en}`,
    );
  });

  it('lists the left-out documents for change_needs_two_values, not for other refusals', () => {
    const targets: CalculationTarget[] = [
      { id: doc(1), name: 'p1.md' },
      { id: doc(2), name: 'p2.md' },
    ];
    const rows: AgentCalculationRow[] = [
      { documentId: doc(1), status: 'used', value: '1', unit: null, currency: null, excerpt: null },
      {
        documentId: doc(2),
        status: 'scaled',
        value: null,
        unit: null,
        currency: null,
        excerpt: null,
      },
    ];
    const over = {
      rows,
      results: [],
      request: { item: 'oats', measure: null, operations: ['change' as const] },
    };
    const change = buildCalculationAnswer(
      result({ ...over, refusal: 'change_needs_two_values' }),
      targets,
      PID,
      'en',
    );
    expect(change.text).toContain(`Not used: p2.md (${CALCULATION_TEXTS.en.reasons.scaled}).`);
    const mixed = buildCalculationAnswer(
      result({ ...over, refusal: 'mixed_unit' }),
      targets,
      PID,
      'en',
    );
    expect(mixed.text).not.toContain('Not used');
  });

  it('names the documents a calculation uses when the question may narrow it (#460), in en and nl', () => {
    const { targets } = thirteen();
    const narrowed = result({
      refusal: 'period_unsupported',
      request: null,
      rows: [],
      results: [],
    });
    const en = buildCalculationAnswer(narrowed, targets, PID, 'en');
    expect(en.text).toBe(
      'The question may be about only some of the periods, and I could not tell which. Name ' +
        'them as months, quarters, years or periods, for example "in March 2026", "in Q3", ' +
        '"from period 3 to 5" or "in the first six periods", or ask without limiting the ' +
        'periods to use every document in this project: period-01.xlsx, period-02.xlsx, ' +
        `period-03.xlsx and 10 more.\n\n${NOTES.en}`,
    );
    expect(en.snippets).toEqual([]);
    expect(en.summary.results).toEqual([]);
    expect(en.summary.documentsUsed).toBe(0);
    const two = buildCalculationAnswer(narrowed, targets.slice(0, 2), PID, 'nl');
    expect(two.text).toBe(
      'De vraag gaat misschien over een deel van de perioden, en ik kon niet opmaken welke. ' +
        'Noem ze als maanden, kwartalen, jaren of perioden, bijvoorbeeld "in maart 2026", ' +
        '"in Q3", "van periode 3 t/m 5" of "in de eerste zes periodes", of stel de vraag ' +
        'zonder de perioden te beperken om elk document in dit project te gebruiken: ' +
        `period-01.xlsx, period-02.xlsx.\n\n${NOTES.nl}`,
    );
    // Display names are data: escaped like everywhere else in the answer.
    const odd = buildCalculationAnswer(
      narrowed,
      [{ id: doc(1), name: 'a|b [prj-0-0].md' }, targets[1]],
      PID,
      'en',
    );
    expect(odd.text).not.toContain('[prj-0-0]');
    expect(odd.text).not.toContain('a|b');
  });

  it('says which documents a selection of periods used and leaves the others out of "Not used" (#353)', () => {
    const { targets, rows } = thirteen();
    // Periods 1 to 3 asked; period 2 has no value, period 3's name does not tell its period.
    const selectedRows = rows.map((row, i): AgentCalculationRow => {
      if (i === 1) return { ...row, status: 'not_found', value: null, excerpt: null };
      if (i === 2) return { ...row, status: 'period_unknown', value: null, excerpt: null };
      if (i > 2) return { ...row, status: 'not_selected', value: null, excerpt: null };
      return row;
    });
    const selection = result({
      rows: selectedRows,
      results: [{ operation: 'average', value: '0.201', display: '0.201' }],
      documentsUsed: 1,
      documentsSelected: 2,
    });
    const en = buildCalculationAnswer(selection, targets, PID, 'en');
    expect(en.text).toContain(
      'Calculated over the periods the question names: 2 of the 13 documents in this project ' +
        '(period-01.xlsx, period-02.xlsx).',
    );
    expect(en.text).toContain(
      '**This result is incomplete: 2 of 3 documents are not counted (see below).**',
    );
    expect(en.text).toContain(
      `Used 1 of 3 documents. Not used: period-02.xlsx (${CALCULATION_TEXTS.en.reasons.not_found}), ` +
        `period-03.xlsx (${CALCULATION_TEXTS.en.reasons.period_unknown}).`,
    );
    expect(en.text).not.toContain(CALCULATION_TEXTS.en.reasons.not_selected);
    expect(en.text).not.toContain('period-04.xlsx');
    expect(en.snippets.map((snippet) => snippet.title)).toEqual(['period-01.xlsx']);
    expect(en.summary.documentsSelected).toBe(2);
    expect(en.summary.documentsTotal).toBe(13);
    expect(en.summary.rows[4].status).toBe('not_selected');
    const nl = buildCalculationAnswer(selection, targets, PID, 'nl');
    expect(nl.text).toContain(
      'Berekend over de perioden die de vraag noemt: 2 van de 13 documenten in dit project ' +
        '(period-01.xlsx, period-02.xlsx).',
    );
    expect(nl.text).toContain(`period-03.xlsx (${CALCULATION_TEXTS.nl.reasons.period_unknown})`);
    // Without a selection the summary has no documentsSelected.
    expect(buildCalculationAnswer(result(), targets, PID, 'en').summary).not.toHaveProperty(
      'documentsSelected',
    );
  });

  it('refuses a selection of periods without a document and says which names tell no period, in en and nl', () => {
    const { targets } = thirteen();
    const three = targets.slice(0, 3);
    const none = result({
      refusal: 'period_no_match',
      results: [],
      documentsUsed: 0,
      documentsSelected: 0,
      rows: three.map((t, i) => ({
        documentId: t.id,
        status: i === 2 ? 'period_unknown' : 'not_selected',
        value: null,
        unit: null,
        currency: null,
        excerpt: null,
      })),
    });
    const en = buildCalculationAnswer(none, three, PID, 'en');
    expect(en.text).toBe(
      'None of the documents in this project is from the periods the question names, as far as ' +
        'their names tell: period-01.xlsx, period-02.xlsx, period-03.xlsx. A document counts for ' +
        'a period when its name holds that period or date, such as "Period 3" or "2026-03". ' +
        `Not used: period-03.xlsx (${CALCULATION_TEXTS.en.reasons.period_unknown}).\n\n${NOTES.en}`,
    );
    expect(en.snippets).toEqual([]);
    expect(en.summary.refusal).toBe('period_no_match');
    const nl = buildCalculationAnswer(none, three, PID, 'nl');
    expect(nl.text).toBe(
      'Geen van de documenten in dit project is uit de perioden die de vraag noemt, voor zover ' +
        'hun namen dat zeggen: period-01.xlsx, period-02.xlsx, period-03.xlsx. Een document telt ' +
        'voor een periode als zijn naam die periode of datum bevat, zoals "Periode 3" of ' +
        `"2026-03". Niet gebruikt: period-03.xlsx (${CALCULATION_TEXTS.nl.reasons.period_unknown}).` +
        `\n\n${NOTES.nl}`,
    );
  });

  it('asks to name the figure when the question named none (measure_missing), in en and nl', () => {
    const { targets } = thirteen();
    const noMeasure = result({
      refusal: 'measure_missing',
      request: { item: 'Example grain A', measure: null, operations: ['average'] },
      rows: thirteen().rows.map((row) => ({ ...row, status: 'ambiguous', value: null })),
    });
    expect(buildCalculationAnswer(noMeasure, targets, PID, 'en').text).toBe(
      'The documents give more than one figure for Example grain A, and the question does not ' +
        'say which one to calculate. Name the figure, for example: "What is the average price ' +
        `of Example grain A?"\n\n${NOTES.en}`,
    );
    expect(buildCalculationAnswer(noMeasure, targets, PID, 'nl').text).toBe(
      'De documenten geven meer dan één getal voor Example grain A, en de vraag zegt niet welk ' +
        'ik moet berekenen. Noem het getal, bijvoorbeeld: "Wat is de gemiddelde prijs van ' +
        `Example grain A?"\n\n${NOTES.nl}`,
    );
  });
});

describe('a unit per kg or a quantity in kg (#452)', () => {
  const targets: CalculationTarget[] = [
    { id: doc(1), name: 'appels-1.md' },
    { id: doc(2), name: 'appels-2.md' },
  ];

  /** "Prijs per kg" (or "Gewicht (kg)") with Appels 2,40 and 2,60, no currency. */
  function appels(unitKind?: 'per' | 'quantity', currency: string | null = null) {
    const kind = unitKind === undefined ? {} : { unitKind };
    const rows: AgentCalculationRow[] = ['2.40', '2.60'].map((value, i) => ({
      documentId: doc(i + 1),
      status: 'used',
      value,
      unit: 'kg',
      ...kind,
      currency,
      excerpt: `| Appels | ${value.replace('.', ',')} |`,
    }));
    return result({
      request: { item: 'appels', measure: 'prijs', operations: ['average', 'change'] },
      rows,
      results: [
        { operation: 'average', value: '2.5', display: '2.50' },
        {
          operation: 'change',
          value: '0.2',
          display: '+0.20',
          fromDocumentId: doc(1),
          toDocumentId: doc(2),
        },
      ],
      currency,
      unit: 'kg',
      ...kind,
      documentsUsed: 2,
      documentsTotal: 2,
    });
  }

  it('shows a value per kg as "2.40 per kg" (nl "2,40 per kg"), never as a weight', () => {
    const en = buildCalculationAnswer(appels('per'), targets, PID, 'en');
    expect(en.text).toContain('- Average: **2.50 per kg**');
    expect(en.text).toContain('- Change from appels-1.md to appels-2.md: **+0.20 per kg**');
    expect(en.text).toContain('| appels-1.md | 2.40 per kg | [prj-0-0] |');
    expect(en.text).not.toMatch(/\d kg/);
    expect(en.summary.unitKind).toBe('per');

    const nl = buildCalculationAnswer(
      { ...appels('per'), results: [{ operation: 'average', value: '2.5', display: '2,50' }] },
      targets,
      PID,
      'nl',
    );
    expect(nl.text).toContain('- Gemiddelde: **2,50 per kg**');
    expect(nl.text).toContain('| appels-2.md | 2,60 per kg | [prj-1-0] |');
  });

  it('shows the value of a row without an excerpt per kg in its snippet too', () => {
    const plain = appels('per');
    plain.rows = plain.rows.map((row) => ({ ...row, excerpt: null }));
    const answer = buildCalculationAnswer(plain, targets, PID, 'en');
    expect(answer.snippets.map((s) => s.text)).toEqual(['2.40 per kg', '2.60 per kg']);
  });

  it('still shows a quantity, or a result without a kind (an older agent), as "2.40 kg"', () => {
    for (const kind of ['quantity', undefined] as const) {
      const answer = buildCalculationAnswer(appels(kind), targets, PID, 'en');
      expect(answer.text).toContain('- Average: **2.50 kg**');
      expect(answer.text).toContain('| appels-1.md | 2.40 kg | [prj-0-0] |');
      expect(answer.text).not.toContain('per kg');
      expect(answer.summary.unitKind).toBe(kind);
    }
  });

  it('shows a row without a kind of its own with the kind of the result', () => {
    const mixed = appels('per');
    mixed.rows = mixed.rows.map((row, i) =>
      i === 0 ? row : { ...row, unitKind: undefined, excerpt: null },
    );
    const answer = buildCalculationAnswer(mixed, targets, PID, 'en');
    expect(answer.text).toContain('| appels-2.md | 2.60 per kg | [prj-1-0] |');
    expect(answer.snippets[1]?.text).toBe('2.60 per kg');
  });

  it('keeps "€ 2.40 / kg" for a price with a currency, and "5%" for a percentage', () => {
    const euro = buildCalculationAnswer(appels('per', 'EUR'), targets, PID, 'en');
    expect(euro.text).toContain('- Average: **€ 2.50 / kg**');
    expect(euro.text).toContain('| appels-1.md | € 2.40 / kg | [prj-0-0] |');
    const percent = buildCalculationAnswer({ ...appels('per'), unit: '%' }, targets, PID, 'en');
    expect(percent.text).toContain('- Average: **2.50%**');
  });
});

describe('formatting helpers', () => {
  it('formats exact decimals with the separators of the language, digits unchanged', () => {
    expect(formatDecimal('1234567.0100', 'en')).toBe('1,234,567.0100');
    expect(formatDecimal('1234567.0100', 'nl')).toBe('1.234.567,0100');
    expect(formatDecimal('-0.5', 'nl')).toBe('-0,5');
    expect(formatDecimal('999', 'en')).toBe('999');
  });

  it('flattens and cuts long text', () => {
    expect(markdownText('a\r\nb\tc\u202Ed')).toBe('a b cd');
    expect(markdownText('x'.repeat(300))).toHaveLength(120);
  });

  it('keeps emphasis in an explanation but drops control characters', () => {
    expect(explanationText('**A**\u0007 rose\n\n\n\nby 2.')).toBe('**A** rose\n\nby 2.');
  });
});
