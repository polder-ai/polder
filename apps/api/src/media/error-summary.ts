/**
 * An error as the gateway logs it (unexpected errors, failed upstream calls): never what the
 * client sees, and never the whole message, which can carry upstream text.
 */

/** Longest error message the log keeps. */
export const MAX_LOGGED_MESSAGE = 200;

/**
 * The error's name and its message cut to MAX_LOGGED_MESSAGE characters. Only the name of a
 * SyntaxError: its message can quote the input JSON.parse failed on (an upstream answer, #397).
 * Checked by shape, not `instanceof`: fetch's body parsers can throw an error of another realm.
 */
export function errorSummary(err: unknown): string {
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
