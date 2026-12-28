/**
 * The index status (issue #225): the `index` block of `GET /v1/status` of the agent with the
 * `index-status` capability (ADR 0025), checked strictly and translated to IndexStatusResponse
 * (packages/shared-types).
 *
 * Agent block (snake_case):
 *   index: { roots: [{ key, path }],
 *            run: null | { id, state, phase, files_done, files_total, files_failed,
 *                          started_at, ended_at, error, files_unclassified? },
 *            uploads_folder?: string | null,
 *            files_to_retry?: number, files_unclassified?: number,
 *            ocr_available?: boolean, ocr_switch?: 'on' | 'off' | 'config_off' }
 *
 * Mapping: `phase`, `filesDone` and `filesTotal` are the run's values while it is `running`,
 * else null; `failed` is the run's `files_failed` (0 without a run); `lastRun` the run with a
 * string id; `uploadsFolder` the agent's `uploads_folder` (ADR 0020), cleaned like a root path,
 * and left out when an older agent does not send it; `filesToRetry` the agent's `files_to_retry`
 * (issue #402), `filesUnclassified` the agent's `files_unclassified` (issue #401), and
 * `ocrAvailable` and `ocrSwitch` whether it reads scans (issues #486, #472), each left out in the
 * same way, and so is the run's own `filesUnclassified`. Every other key of `/v1/status`
 * (`last_run`, `stats`, ...) and of the block is dropped. The run's `error` is a plain text:
 * control and bidi characters become spaces, and it is cut to ERROR_MAX_CHARS characters.
 *
 * Anything unexpected (a missing block, an unknown state or phase, a wrong type, a negative
 * count, a timestamp that is not ISO 8601) makes the whole answer `agent: 'error'`; an agent
 * that cannot be reached `agent: 'unavailable'`. Both answer `status: null`.
 *
 * Logging: a warning when the agent's state changes (ok to unavailable or error, and between
 * those two), an info line when it is back; nothing on a poll that changes nothing. The log
 * names the failing field at most, never a path or a text from the agent.
 */

import { Injectable, Logger } from '@nestjs/common';
import type {
  IndexOcrSwitch,
  IndexPhase,
  IndexRoot,
  IndexRun,
  IndexRunState,
  IndexStatus,
  IndexStatusResponse,
} from '@polder-ai/shared-types';

import { IndexAgentUnavailableError, IndexStatusClient } from './index-status.client';

/** Longest run error the gateway passes on, in characters. */
export const ERROR_MAX_CHARS = 500;

const STATES: ReadonlySet<string> = new Set<IndexRunState>([
  'running',
  'finished',
  'failed',
  'interrupted',
]);
const PHASES: ReadonlySet<string> = new Set<IndexPhase>(['scan', 'parse', 'classify', 'embed']);
const OCR_SWITCH: ReadonlySet<string> = new Set<IndexOcrSwitch>(['on', 'off', 'config_off']);

/** ISO 8601 date and time, as Python's isoformat() writes it, with or without an offset. */
const ISO_DATE_TIME = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,9})?(Z|[+-]\d{2}:\d{2})?$/;

/** C0 and C1 controls, line and paragraph separators, and bidi embeddings and isolates. */
const UNSAFE_CHARS = /[\p{Cc}\u2028\u2029\u202A-\u202E\u2066-\u2069]+/gu;

/** The agent's answer does not have the contract's shape; `field` names where it broke. */
class MalformedStatusError extends Error {
  constructor(readonly field: string) {
    super(`unexpected value of ${field}`);
    this.name = 'MalformedStatusError';
  }
}

type AgentState = IndexStatusResponse['agent'];

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function count(value: unknown, field: string): number {
  if (typeof value !== 'number' || !Number.isSafeInteger(value) || value < 0) {
    throw new MalformedStatusError(field);
  }
  return value;
}

function countOrNull(value: unknown, field: string): number | null {
  return value === null ? null : count(value, field);
}

function nonEmptyString(value: unknown, field: string): string {
  if (typeof value !== 'string' || value.length === 0) throw new MalformedStatusError(field);
  return value;
}

function timestamp(value: unknown, field: string): string {
  if (typeof value !== 'string' || !ISO_DATE_TIME.test(value) || Number.isNaN(Date.parse(value))) {
    throw new MalformedStatusError(field);
  }
  return value;
}

/** The run error as plain text: unsafe characters out, at most ERROR_MAX_CHARS; null if empty. */
export function cleanError(value: string): string | null {
  const text = Array.from(value.replace(UNSAFE_CHARS, ' ').trim())
    .slice(0, ERROR_MAX_CHARS)
    .join('')
    .trimEnd();
  return text.length > 0 ? text : null;
}

/**
 * A root key or path for display: each control or bidi character becomes U+FFFD, so a folder
 * name cannot reorder or hide what is shown, and the replacement stays visible.
 */
export function cleanRootText(value: string): string {
  return value.replace(UNSAFE_CHARS, (chars) => '\uFFFD'.repeat(Array.from(chars).length));
}

function parseRoots(value: unknown): IndexRoot[] {
  if (!Array.isArray(value)) throw new MalformedStatusError('index.roots');
  return value.map((root: unknown, i) => {
    if (!isRecord(root)) throw new MalformedStatusError(`index.roots[${i}]`);
    return {
      key: cleanRootText(nonEmptyString(root['key'], `index.roots[${i}].key`)),
      path: cleanRootText(nonEmptyString(root['path'], `index.roots[${i}].path`)),
    };
  });
}

interface ParsedRun {
  run: IndexRun;
  phase: IndexPhase | null;
  filesDone: number | null;
  filesTotal: number | null;
}

function parseRun(value: Record<string, unknown>): ParsedRun {
  const state = value['state'];
  if (typeof state !== 'string' || !STATES.has(state)) {
    throw new MalformedStatusError('index.run.state');
  }
  const phase = value['phase'];
  if (phase !== null && (typeof phase !== 'string' || !PHASES.has(phase))) {
    throw new MalformedStatusError('index.run.phase');
  }
  const filesDone = countOrNull(value['files_done'], 'index.run.files_done');
  const filesTotal = countOrNull(value['files_total'], 'index.run.files_total');
  const error = value['error'];
  if (error !== null && typeof error !== 'string') {
    throw new MalformedStatusError('index.run.error');
  }
  const endedAt = value['ended_at'];
  const running = state === 'running';
  return {
    run: {
      id: String(count(value['id'], 'index.run.id')),
      state: state as IndexRunState,
      startedAt: timestamp(value['started_at'], 'index.run.started_at'),
      endedAt: endedAt === null ? null : timestamp(endedAt, 'index.run.ended_at'),
      error: error === null ? null : cleanError(error),
      filesFailed: count(value['files_failed'], 'index.run.files_failed'),
      ...parseFilesUnclassified(value, 'index.run'),
    },
    phase: running ? (phase as IndexPhase | null) : null,
    filesDone: running ? filesDone : null,
    filesTotal: running ? filesTotal : null,
  };
}

/** `uploadsFolder` of IndexStatus: absent from an agent that predates uploads. */
function parseUploadsFolder(index: Record<string, unknown>): Pick<IndexStatus, 'uploadsFolder'> {
  if (!('uploads_folder' in index)) return {};
  const folder = index['uploads_folder'];
  if (folder === null) return { uploadsFolder: null };
  return { uploadsFolder: cleanRootText(nonEmptyString(folder, 'index.uploads_folder')) };
}

/** `filesToRetry` of IndexStatus: absent from an agent that does not count the failed files. */
function parseFilesToRetry(index: Record<string, unknown>): Pick<IndexStatus, 'filesToRetry'> {
  if (!('files_to_retry' in index)) return {};
  return { filesToRetry: count(index['files_to_retry'], 'index.files_to_retry') };
}

/** `filesUnclassified` of IndexStatus or IndexRun: absent when the agent does not say. */
function parseFilesUnclassified(
  block: Record<string, unknown>,
  where: string,
): Pick<IndexStatus, 'filesUnclassified'> {
  if (!('files_unclassified' in block)) return {};
  return { filesUnclassified: count(block['files_unclassified'], `${where}.files_unclassified`) };
}

/** Whether the agent reads scans: absent from an agent that does not say. */
function parseOcr(index: Record<string, unknown>): Pick<IndexStatus, 'ocrAvailable' | 'ocrSwitch'> {
  const out: Pick<IndexStatus, 'ocrAvailable' | 'ocrSwitch'> = {};
  if ('ocr_available' in index) {
    const available = index['ocr_available'];
    if (typeof available !== 'boolean') throw new MalformedStatusError('index.ocr_available');
    out.ocrAvailable = available;
  }
  if ('ocr_switch' in index) {
    const state = index['ocr_switch'];
    if (typeof state !== 'string' || !OCR_SWITCH.has(state)) {
      throw new MalformedStatusError('index.ocr_switch');
    }
    out.ocrSwitch = state as IndexOcrSwitch;
  }
  return out;
}

/** The agent's `GET /v1/status` body as IndexStatus; MalformedStatusError on any other shape. */
export function parseIndexStatus(body: unknown): IndexStatus {
  if (!isRecord(body)) throw new MalformedStatusError('the body');
  const index = body['index'];
  if (!isRecord(index)) throw new MalformedStatusError('index');
  const roots = parseRoots(index['roots']);
  const uploads = {
    ...parseUploadsFolder(index),
    ...parseFilesToRetry(index),
    ...parseFilesUnclassified(index, 'index'),
    ...parseOcr(index),
  };
  const run = index['run'];
  if (run === null) {
    return {
      phase: null,
      filesDone: null,
      filesTotal: null,
      failed: 0,
      roots,
      lastRun: null,
      ...uploads,
    };
  }
  if (!isRecord(run)) throw new MalformedStatusError('index.run');
  const parsed = parseRun(run);
  return {
    phase: parsed.phase,
    filesDone: parsed.filesDone,
    filesTotal: parsed.filesTotal,
    failed: parsed.run.filesFailed,
    roots,
    lastRun: parsed.run,
    ...uploads,
  };
}

@Injectable()
export class IndexStatusService {
  private readonly logger = new Logger(IndexStatusService.name);

  /** What the last call found; null before the first one. */
  private lastAgent: AgentState | null = null;

  constructor(private readonly client: IndexStatusClient) {}

  /** The index status for the admin. Never throws on an agent problem. */
  async status(options: { requestId?: string } = {}): Promise<IndexStatusResponse> {
    let body: unknown;
    try {
      body = await this.client.status(options);
    } catch (err) {
      const agent: AgentState = err instanceof IndexAgentUnavailableError ? 'unavailable' : 'error';
      this.changed(agent, err instanceof Error ? err.message : 'unexpected failure');
      return { agent, status: null };
    }
    try {
      const status = parseIndexStatus(body);
      this.changed('ok', '');
      return { agent: 'ok', status };
    } catch (err) {
      if (!(err instanceof MalformedStatusError)) throw err;
      this.changed('error', `filesystem agent status: ${err.message}`);
      return { agent: 'error', status: null };
    }
  }

  /** Logs a change of the agent's state, once; `reason` holds no data from the agent. */
  private changed(agent: AgentState, reason: string): void {
    const before = this.lastAgent;
    this.lastAgent = agent;
    if (agent === before) return;
    if (agent === 'ok') {
      if (before !== null) this.logger.log('index status: the filesystem agent answers again');
      return;
    }
    this.logger.warn(`index status: ${reason}`);
  }
}
