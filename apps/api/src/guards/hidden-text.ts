/**
 * Hidden text: the characters U+E0000 to U+E0FFF, which no font shows and a model can read, so a
 * document can hold an instruction that nobody sees. The tag characters mirror ASCII, and the 240
 * supplementary variation selectors can stand for any byte.
 *
 * Two uses are valid. The flags of England, Scotland and Wales are a black flag, five tag letters
 * and a cancel tag: those three stay, and no other sequence, which could spell out a text. A
 * variation selector picks another drawing of the same Chinese or Japanese character: it goes, and
 * the character stays.
 */

/** The tag letters of gbeng, gbsct and gbwls. */
const FLAGS = ['gbeng', 'gbsct', 'gbwls'].map((code) =>
  [...code].map((ch) => String.fromCodePoint(0xe0000 + ch.charCodeAt(0))).join(''),
);
const HIDDEN = new RegExp(
  String.raw`(\u{1F3F4}(?:${FLAGS.join('|')})\u{E007F})|[\u{E0000}-\u{E0FFF}]+`,
  'gu',
);

/** `text` without hidden characters outside a flag; the same string when it has none. */
export function stripHiddenText(text: string): string {
  return text.replace(HIDDEN, (_run, flag: string | undefined) => flag ?? '');
}
