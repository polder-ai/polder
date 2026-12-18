/**
 * An error as the gateway logs it (unexpected errors, failed upstream calls): never what the
 * client sees, and never the whole message, which can carry upstream text.
 */

/** Longest error message the log keeps. */
export const MAX_LOGGED_MESSAGE = 200;

/** Longest driver error code the log keeps (`SQLITE_CONSTRAINT_UNIQUE`, `23505`). */
const MAX_LOGGED_CODE = 64;

/**
 * The error's name and its message cut to MAX_LOGGED_MESSAGE characters. Only the name of a
 * SyntaxError: its message can quote the input JSON.parse failed on (an upstream answer, #397).
 * Only the name and the code of a database driver error (TypeORM's QueryFailedError, or anything
 * that carries `driverError`, `query` or `parameters`): its message can quote the statement and
 * the values bound to it, which hold questions and answers.
 * Checked by shape, not `instanceof`: fetch's body parsers can throw an error of another realm.
 */
export function errorSummary(err: unknown): string {
  if (isDriverError(err)) return driverSummary(err);
  if (!isErrorLike(err)) return typeof err;
  if (err.name === 'SyntaxError') return err.name;
  const message =
    err.message.length > MAX_LOGGED_MESSAGE
      ? `${err.message.slice(0, MAX_LOGGED_MESSAGE)}…`
      : err.message;
  return `${err.name}: ${message}`;
}

function isErrorLike(err: unknown): err is { name: string; message: string } {
  if (err instanceof Error) return true;
  if (typeof err !== 'object' || err === null) return false;
  const { name, message } = err as { name?: unknown; message?: unknown };
  return typeof name === 'string' && typeof message === 'string';
}

/** A database driver error: TypeORM's QueryFailedError, or an object shaped like one. */
function isDriverError(err: unknown): err is Record<string, unknown> {
  if (typeof err !== 'object' || err === null) return false;
  const e = err as Record<string, unknown>;
  return (
    e['name'] === 'QueryFailedError' || 'driverError' in e || 'query' in e || 'parameters' in e
  );
}

/** `Name` or `Name (code)`: the code of the error or of its `driverError`, when it is a plain one. */
function driverSummary(err: Record<string, unknown>): string {
  const name = typeof err['name'] === 'string' && err['name'] !== '' ? err['name'] : 'Error';
  const driver = err['driverError'];
  const code =
    plainCode(err['code']) ??
    (typeof driver === 'object' && driver !== null
      ? plainCode((driver as Record<string, unknown>)['code'])
      : undefined);
  return code === undefined ? name : `${name} (${code})`;
}

/** A code made of letters, digits, `_`, `.` and `-` only, cut to MAX_LOGGED_CODE; else undefined. */
function plainCode(value: unknown): string | undefined {
  const text = typeof value === 'number' && Number.isFinite(value) ? String(value) : value;
  if (typeof text !== 'string' || !/^[A-Za-z0-9_.-]+$/.test(text)) return undefined;
  return text.slice(0, MAX_LOGGED_CODE);
}
