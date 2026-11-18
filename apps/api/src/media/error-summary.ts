/**
 * An unexpected error as the gateway logs it (media and documents controllers): never what the
 * client sees, and never the whole message, which can carry upstream text.
 */

/** Longest error message the log keeps. */
export const MAX_LOGGED_MESSAGE = 200;

/**
 * The error's name and its message cut to MAX_LOGGED_MESSAGE characters. Only the name of a
 * SyntaxError: its message can quote the input JSON.parse failed on.
 */
export function errorSummary(err: unknown): string {
  if (!(err instanceof Error)) return typeof err;
  if (err instanceof SyntaxError) return err.name;
  const message =
    err.message.length > MAX_LOGGED_MESSAGE
      ? `${err.message.slice(0, MAX_LOGGED_MESSAGE)}…`
      : err.message;
  return `${err.name}: ${message}`;
}
