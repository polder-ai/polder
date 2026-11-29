/**
 * Renderer for assistant messages with `kind === 'document-tool-result'`,
 * for any tool. What it shows comes from the tool's result description
 * (`DocumentTool.result` from `GET /tools`): one section per field, in the
 * order and with the labels the service gives, the value rendered by kind:
 *   - text, number, date, boolean: one line, numbers and dates in the UI
 *     language;
 *   - list: chips;
 *   - countries: chips with flag emoji, country name in the UI language and
 *     the ISO 3166-1 alpha-2 code;
 *   - table: a table with the field's columns.
 * A kind this app does not know is shown as text; a value the tool did not
 * find as "not found". Without a description (the tool is no longer listed)
 * the fields are guessed from the payload, labelled with their keys.
 *
 * Also:
 *   - Header line: tool label + filename (when present).
 *   - Confidence badge when `bestConfidence < 0.6` so users notice that the
 *     extractor's signal was weak (e.g. postcode-only fallback).
 *   - Collapsible "Evidence" section, default-collapsed and only when there
 *     is evidence; expanding reveals one row per evidence entry (page +
 *     confidence + snippet in code style).
 *
 * Every value is document data: it is interpolated as text, never as HTML.
 */

import { Component, computed, inject, input, signal } from '@angular/core';
import { TranslocoPipe } from '@jsverse/transloco';
import {
  type DocumentToolCellKind,
  type DocumentToolResult,
  type DocumentToolResultField,
  isDocumentToolFieldKind,
} from '@polder-ai/shared-types';

import { LanguageService } from '../../i18n/language.service';
import {
  formatResultDate,
  formatResultNumber,
  inferResultFields,
  isEmptyResultValue,
  iso2ToFlag,
  iso2ToLabel,
  resultValueText,
} from '../../models/document-tool.model';

/** One rendered value: plain text, or a translation key (yes / no). */
interface Cell {
  text: string;
  i18nKey: string | null;
}

interface Chip {
  text: string;
  /** Flag emoji of a country chip, else ''. */
  flag: string;
  /** ISO code of a country chip, else null. */
  code: string | null;
}

/** One field, ready for the template. Only the members of its `display` are filled. */
interface FieldView {
  key: string;
  label: string;
  display: 'empty' | 'line' | 'chips' | 'table';
  cell: Cell;
  chips: Chip[];
  columns: { key: string; label: string }[];
  rows: Cell[][];
}

const LOW_CONFIDENCE_THRESHOLD = 0.6;

@Component({
  selector: 'pl-document-tool-result',
  imports: [TranslocoPipe],
  template: `
    <article class="card" data-testid="doc-tool-result">
      <header class="card-header">
        <span class="card-title">{{
          toolLabel() ?? ('chat.documentResult.title' | transloco)
        }}</span>
        @if (fileName()) {
          <span class="card-file" [attr.title]="fileName()">{{ fileName() }}</span>
        }
        @if (lowConfidence()) {
          <span
            class="badge badge-low"
            data-testid="doc-tool-low-confidence"
            [attr.aria-label]="'chat.documentResult.lowConfidence' | transloco"
          >
            {{ 'chat.documentResult.lowConfidence' | transloco }}
          </span>
        }
      </header>

      @for (field of fieldViews(); track field.key) {
        <section class="section" [attr.data-testid]="'doc-tool-field-' + field.key">
          <h3 class="section-title">{{ field.label }}</h3>
          @switch (field.display) {
            @case ('empty') {
              <p class="empty">{{ 'chat.documentResult.notFound' | transloco }}</p>
            }
            @case ('line') {
              <p class="value" data-testid="doc-tool-value">
                @if (field.cell.i18nKey) {
                  {{ field.cell.i18nKey | transloco }}
                } @else {
                  {{ field.cell.text }}
                }
              </p>
            }
            @case ('chips') {
              <ul class="chips">
                @for (chip of field.chips; track $index) {
                  <li class="chip" [attr.aria-label]="chip.text" data-testid="doc-tool-chip">
                    @if (chip.flag) {
                      <span class="chip-flag" aria-hidden="true">{{ chip.flag }}</span>
                    }
                    <span class="chip-name">{{ chip.text }}</span>
                    @if (chip.code) {
                      <span class="chip-iso">{{ chip.code }}</span>
                    }
                  </li>
                }
              </ul>
            }
            @case ('table') {
              <div class="table-wrap">
                <table class="table" [attr.aria-label]="field.label" data-testid="doc-tool-table">
                  <thead>
                    <tr>
                      @for (column of field.columns; track column.key) {
                        <th scope="col">{{ column.label }}</th>
                      }
                    </tr>
                  </thead>
                  <tbody>
                    @for (row of field.rows; track $index) {
                      <tr>
                        @for (cell of row; track $index) {
                          <td>
                            @if (cell.i18nKey) {
                              {{ cell.i18nKey | transloco }}
                            } @else {
                              {{ cell.text }}
                            }
                          </td>
                        }
                      </tr>
                    }
                  </tbody>
                </table>
              </div>
            }
          }
        </section>
      } @empty {
        <p class="empty">{{ 'chat.documentResult.noFields' | transloco }}</p>
      }

      @if (result().evidence.length > 0) {
        <section class="evidence">
          <button
            type="button"
            class="evidence-toggle"
            data-testid="doc-tool-evidence-toggle"
            [attr.aria-expanded]="evidenceOpen()"
            (click)="toggleEvidence()"
          >
            <span class="caret" [class.caret-open]="evidenceOpen()" aria-hidden="true">▸</span>
            {{ 'chat.documentResult.evidence' | transloco: { count: result().evidence.length } }}
          </button>
          @if (evidenceOpen()) {
            <ul class="evidence-list" data-testid="doc-tool-evidence-list">
              @for (row of result().evidence; track $index) {
                <li class="evidence-row">
                  <div class="evidence-meta">
                    <span class="evidence-page">p. {{ row.page }}</span>
                    <span class="evidence-conf">conf {{ formatConf(row.confidence) }}</span>
                  </div>
                  <pre class="evidence-snippet">{{ row.snippet }}</pre>
                </li>
              }
            </ul>
          }
        </section>
      }
    </article>
  `,
  styles: [
    `
      :host {
        display: block;
      }
      .card {
        border: 1px solid var(--pl-border);
        border-radius: var(--pl-radius);
        background: var(--pl-bg-muted);
        padding: 14px 16px;
        max-width: min(720px, 100%);
        font-size: 0.92rem;
      }
      .card-header {
        display: flex;
        align-items: center;
        gap: 10px;
        flex-wrap: wrap;
        margin-bottom: 10px;
      }
      .card-title {
        font-weight: 600;
      }
      .card-file {
        color: var(--pl-fg-muted);
        font-size: 0.82rem;
        max-width: 280px;
        overflow: hidden;
        text-overflow: ellipsis;
        white-space: nowrap;
      }
      .badge {
        display: inline-block;
        padding: 2px 8px;
        border-radius: 999px;
        font-size: 0.72rem;
        font-weight: 600;
        text-transform: lowercase;
        letter-spacing: 0.02em;
      }
      .badge-low {
        background: var(--pl-accent-special-bg);
        color: var(--pl-accent-special-text);
        border: 1px solid var(--pl-accent-special-border);
      }
      .section {
        margin: 10px 0;
      }
      .section-title {
        margin: 0 0 6px;
        font-size: 0.82rem;
        text-transform: uppercase;
        letter-spacing: 0.04em;
        color: var(--pl-fg-muted);
        font-weight: 600;
      }
      .chips {
        margin: 0;
        padding: 0;
        list-style: none;
        display: flex;
        flex-wrap: wrap;
        gap: 6px;
      }
      .chip {
        display: inline-flex;
        align-items: center;
        gap: 6px;
        padding: 4px 10px;
        background: var(--pl-bg);
        border: 1px solid var(--pl-border);
        border-radius: 999px;
        font-size: 0.85rem;
      }
      .chip-flag {
        font-size: 1rem;
        line-height: 1;
      }
      .chip-iso {
        color: var(--pl-fg-muted);
        font-size: 0.75rem;
        font-variant-numeric: tabular-nums;
        letter-spacing: 0.04em;
      }
      .value {
        margin: 0;
        overflow-wrap: anywhere;
      }
      .table-wrap {
        overflow-x: auto;
      }
      .table {
        border-collapse: collapse;
        font-size: 0.85rem;
      }
      .table th,
      .table td {
        border: 1px solid var(--pl-border);
        padding: 4px 8px;
        text-align: start;
        vertical-align: top;
      }
      .table th {
        background: var(--pl-bg);
        font-weight: 600;
      }
      .empty {
        margin: 0;
        color: var(--pl-fg-muted);
        font-style: italic;
        font-size: 0.85rem;
      }
      .evidence {
        margin-top: 12px;
        padding-top: 10px;
        border-top: 1px dashed var(--pl-border);
      }
      .evidence-toggle {
        display: inline-flex;
        align-items: center;
        gap: 6px;
        background: transparent;
        border: 0;
        color: var(--pl-fg);
        cursor: pointer;
        padding: 4px 6px;
        border-radius: 6px;
        font: inherit;
        font-size: 0.85rem;
      }
      .evidence-toggle:hover,
      .evidence-toggle:focus-visible {
        background: var(--pl-hover);
      }
      .caret {
        display: inline-block;
        transition: transform 120ms ease;
      }
      .caret-open {
        transform: rotate(90deg);
      }
      .evidence-list {
        margin: 8px 0 0;
        padding: 0;
        list-style: none;
        display: flex;
        flex-direction: column;
        gap: 8px;
      }
      .evidence-row {
        background: var(--pl-bg);
        border: 1px solid var(--pl-border);
        border-radius: 8px;
        padding: 8px 10px;
      }
      .evidence-meta {
        display: flex;
        gap: 12px;
        font-size: 0.75rem;
        color: var(--pl-fg-muted);
        margin-bottom: 4px;
      }
      .evidence-snippet {
        margin: 0;
        font-family: var(--pl-font-mono);
        font-size: 0.78rem;
        white-space: pre-wrap;
        word-break: break-word;
        line-height: 1.45;
      }
    `,
  ],
})
export class DocumentToolResultComponent {
  private readonly language = inject(LanguageService);

  readonly result = input.required<DocumentToolResult>();
  readonly toolLabel = input<string | null>(null);
  readonly fileName = input<string | null>(null);

  private readonly _evidenceOpen = signal<boolean>(false);
  readonly evidenceOpen = this._evidenceOpen.asReadonly();

  readonly lowConfidence = computed<boolean>(
    () => this.result().bestConfidence < LOW_CONFIDENCE_THRESHOLD,
  );

  /** The result description of the tool, from `GET /tools`; null when unknown. */
  readonly fields = input<DocumentToolResultField[] | null>(null);

  /** One view per described field, re-rendered when the UI language changes. */
  readonly fieldViews = computed<FieldView[]>(() => {
    const payload = this.result().payload ?? {};
    const lang = this.language.lang();
    const fields = this.fields() ?? inferResultFields(payload);
    return fields.map((field) => fieldView(field, payload[field.key], lang));
  });

  toggleEvidence(): void {
    this._evidenceOpen.update((v) => !v);
  }

  formatConf(value: number): string {
    if (!Number.isFinite(value)) {
      return '—';
    }
    return `${Math.round(value * 100)}%`;
  }
}

function textCell(text: string): Cell {
  return { text, i18nKey: null };
}

/** A single value rendered by its (cell) kind; a value of an unexpected type as text. */
function cellOf(value: unknown, kind: DocumentToolCellKind, lang: string): Cell {
  if (kind === 'number' && typeof value === 'number' && Number.isFinite(value)) {
    return textCell(formatResultNumber(value, lang));
  }
  if (kind === 'boolean' && typeof value === 'boolean') {
    return { text: '', i18nKey: value ? 'chat.documentResult.yes' : 'chat.documentResult.no' };
  }
  if (kind === 'date' && typeof value === 'string') {
    return textCell(formatResultDate(value, lang));
  }
  return textCell(resultValueText(value));
}

function countryChip(value: unknown, lang: string): Chip {
  const code = resultValueText(value).trim().toUpperCase();
  return { text: iso2ToLabel(code, lang), flag: iso2ToFlag(code), code };
}

function fieldView(field: DocumentToolResultField, value: unknown, lang: string): FieldView {
  const view: FieldView = {
    key: field.key,
    label: field.label || field.key,
    display: 'empty',
    cell: textCell(''),
    chips: [],
    columns: [],
    rows: [],
  };
  if (isEmptyResultValue(value)) {
    return view;
  }
  const kind = isDocumentToolFieldKind(field.kind) ? field.kind : 'text';
  if (Array.isArray(value) && (kind === 'list' || kind === 'countries')) {
    view.display = 'chips';
    view.chips = value.map((item) =>
      kind === 'countries'
        ? countryChip(item, lang)
        : { text: resultValueText(item), flag: '', code: null },
    );
    return view;
  }
  if (Array.isArray(value) && kind === 'table') {
    const columns = field.columns ?? [];
    view.display = 'table';
    view.columns = columns.map((column) => ({
      key: column.key,
      label: column.label || column.key,
    }));
    view.rows = value.map((row) =>
      columns.map((column) => {
        const cell =
          row !== null && typeof row === 'object' && !Array.isArray(row)
            ? (row as Record<string, unknown>)[column.key]
            : undefined;
        return isEmptyResultValue(cell) ? textCell('') : cellOf(cell, column.kind, lang);
      }),
    );
    return view;
  }
  view.display = 'line';
  view.cell =
    kind === 'number' || kind === 'boolean' || kind === 'date'
      ? cellOf(value, kind, lang)
      : textCell(resultValueText(value));
  return view;
}
