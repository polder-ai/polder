/**
 * Hidden text: the Unicode tag characters (U+E0000 to U+E007F). They mirror ASCII, no font shows
 * them, and a model can read them, so a document can hold an instruction that nobody sees. Their
 * one valid use is a subdivision flag (England, Scotland, Wales): a black flag, 3 to 6 tag
 * letters or digits, and a cancel tag. Those stay.
 */

const TAGS =
  /(\u{1F3F4}[\u{E0030}-\u{E0039}\u{E0061}-\u{E007A}]{3,6}\u{E007F})|[\u{E0000}-\u{E007F}]+/gu;

/** `text` without tag characters outside a flag; the same string when it has none. */
export function stripHiddenText(text: string): string {
  return text.replace(TAGS, (_run, flag: string | undefined) => flag ?? '');
}
