/**
 * The checks on a Mermaid source before mermaid sees it (#362, #513). Loaded with the first
 * diagram, before mermaid.
 *
 * Mermaid rewrites a source before it parses it: it drops comments, directives and front matter,
 * and changes some characters. A check on the original would read other text than mermaid does, so
 * `drawableText` does the rewriting itself, and both the checks and mermaid get the result. It
 * follows `preprocessDiagram` and `encodeEntities` in mermaid 12.4.1; mermaid-source.spec.ts
 * compares the two with the real library. Check it again on a mermaid upgrade.
 *
 * Mermaid draws in the live page before its SVG is sanitized, so a source that would make the
 * browser load something then is refused.
 */

import { isTooLargeDiagram } from './mermaid-limits';

/** Shape data (`A@{ … }`) with an `img` key: an image node, loaded with `new Image()`. */
const SHAPE_DATA_IMG = /@\{[\s\S]*?["']?\bimg["']?\s*:/i;
/** In shape data: the word `img` in any form, or a backslash (a YAML escape can spell a key). */
const SHAPE_DATA_SUSPECT = /\bimg\b|\\/i;
/** A URL that leaves the page: a scheme the browser fetches, or a (back)slash pair. */
const URL_TOKEN = /https?:|data:|[\\/]{2}/i;
/** A directive whose argument is a link or an icon source. */
const LINK_LINE = /^\s*(?:click|href|link|links|properties)\b/i;
/** A line whose value becomes CSS: style, class and link styles, C4 style calls, directives. */
const STYLE_LINE =
  /^\s*(?:style|classDef|linkStyle|cssClass)\b|Update\w*Style\s*\(|\$(?:bg|border|font)Color/i;
const STYLE_FUNCTION = /url\s*\(|image-set|image\s*\(|cross-fade|element\s*\(|src\s*\(|\\/i;
/**
 * CSS that loads something, wherever it is: a style may start anywhere on a line, or go on on the
 * next one. `url()` without an argument is a method in a class diagram.
 */
const LOADING_CSS = /\burl\((?!\s*\))|image-set\(|\b(?:image|src)\(\s*["'&]/i;
/** A CSS comment inside a word, which mermaid takes out: `u/**\/rl(`. */
const SPLIT_BY_COMMENT = /[\w\\-]\/\*[\s\S]*?\*\/[\w\\(-]/;
/** An HTML tag (`~` becomes `<` in a class diagram), and an attribute that loads. */
const HTML_TAG = /[<~][a-z]/i;
const HTML_IMAGE = /[<~](?:image|use|feimage)[\s/]/i;
const LOADING_ATTRIBUTE = /[\s"'/](?:src|srcset|poster|background)\s*=/i;
/**
 * A `properties` or `details` statement of a sequence diagram: an icon by URL, or the text of any
 * element of the page read as one. It can follow another statement on the line; the statements
 * named first take the rest of the line as their text, and one with an arrow does so too.
 */
const ACTOR_DATA =
  /(?:^|[;}])(?![ \t]*(?:(?:create[ \t]+)?(?:participant|actor)|note|loop|alt|else|opt|par|and|critical|option|break|rect|box|title)\b)[^:;}\n-]*\b(?:properties|details)[ \t]+\S/im;

/** Front matter as `drawableText` lets it through: its first and last line are the only `---`. */
const FRONT_MATTER = /^---[ \t]*\n((?:[\s\S]*?\n)?)---[ \t]*\n/;

/**
 * A `click` or `link` statement that only opens a page, whole: the target is one quoted `http(s)`
 * or relative URL (in a sequence diagram an `http(s)` one after `@`), then at most a tooltip and
 * a window name.
 */
const WEB_LINK =
  /(^|;)[ \t]*(?:(?:click|link)[ \t]+[^\s"';@]+[ \t]+(?:href[ \t]+)?"(?:https?:\/\/|(?!\/\/|[a-z][a-z\d+.-]*:))[^\s"\\]*"(?:[ \t]+"[^"\n\\]*")?(?:[ \t]+_(?:self|blank|parent|top))?|link[ \t]+(?=[^ \t])[^\n"';:@]+:[^\n"';:@]*@[ \t]*https?:\/\/[^\s"';\\]*)[ \t]*(?=;|\r?$)/gim;

/**
 * `source` without the statements that only link a node to a page. The chat never shows a link in
 * a diagram, and mermaid would position the `<a>` around the node, which the sanitizer takes off:
 * the node would land in the corner.
 */
export function withoutWebLinks(source: string): string {
  return source.replace(WEB_LINK, '$1');
}

/** `source` after mermaid's own first step: line ends, quotes in tags, directives and comments. */
function normalized(source: string): string {
  return source
    .replace(/\r\n?/g, '\n')
    .replace(
      /<(\w+)([^>]*)>/g,
      (_tag, name: string, rest: string) => `<${name}${rest.replace(/="([^"]*)"/g, "='$1'")}>`,
    )
    .replace(/%%\{[\s\S]*?\}%%/g, '\n')
    .replace(/^\s*%%(?!\{)[^\n]*\n?/gm, '')
    .trim();
}

/** `text` as mermaid's parser gets it: a `;` after a color goes, so `u;rl(` can become `url(`. */
function encoded(text: string): string {
  return text
    .replace(/style.*:\S*#.*;/g, (line) => line.slice(0, -1))
    .replace(/classDef.*:\S*#.*;/g, (line) => line.slice(0, -1))
    .replace(/#(\w+);/g, 'ﬂ°$1¶ß');
}

/**
 * True when mermaid's two patterns in `encoded` would take long: they try every `style`, `:` and
 * `#` on a line with every other, up to its end.
 */
function isSlowToEncode(text: string): boolean {
  const count = (line: string, pattern: RegExp): number => line.match(pattern)?.length ?? 0;
  return text
    .split('\n')
    .some(
      (line) =>
        count(line, /style|classDef/g) * count(line, /:/g) * (count(line, /#/g) + 1) * line.length >
        2_000_000,
    );
}

/** `text` with the ways to spell a letter in CSS and HTML undone (`u\72l(`, `&#117;rl(`). */
function unescaped(text: string): string {
  return text
    .replace(/&#(?:x([\da-f]{1,6})|(\d{1,7}));?/gi, (_all, hex?: string, dec?: string) =>
      character(hex ? parseInt(hex, 16) : Number(dec)),
    )
    .replace(/&lpar;/g, '(')
    .replace(/&bsol;/g, '\\')
    .replace(/\\(?:([\da-f]{1,6})\s?|([^\n]))/gi, (_all, hex?: string, char?: string) =>
      hex ? character(parseInt(hex, 16)) : (char ?? ''),
    );
}

function character(code: number): string {
  return code <= 0x10ffff ? String.fromCodePoint(code) : '';
}

/** True when `yaml` could hold an alias (`*a` of an `&a`): a few nested ones grow without end. */
function mayHoldYamlAlias(yaml: string): boolean {
  return yaml.includes('&') && yaml.includes('*');
}

/** The parts of `source` inside shape data (`@{ … }`), as mermaid's lexer reads them. */
function shapeData(source: string): string[] {
  const parts: string[] = [];
  let start = source.indexOf('@{');
  while (start >= 0) {
    let i = start + 2;
    let quoted = false;
    for (; i < source.length; i++) {
      const ch = source[i];
      if (ch === '"') {
        quoted = !quoted;
      } else if (ch === '}' && !quoted) {
        break;
      }
    }
    parts.push(source.slice(start + 2, i));
    start = source.indexOf('@{', i);
  }
  return parts;
}

/**
 * True when drawing `text` could make the browser load something: such a diagram is never handed
 * to mermaid and stays a code block. Deliberately broad; a refused diagram is still readable as
 * code.
 */
function isUnsafe(text: string): boolean {
  if (SHAPE_DATA_IMG.test(text)) {
    return true;
  }
  if (
    shapeData(text).some(
      (data) => URL_TOKEN.test(data) || SHAPE_DATA_SUSPECT.test(data) || mayHoldYamlAlias(data),
    )
  ) {
    return true;
  }
  const settings = FRONT_MATTER.exec(text)?.[1] ?? '';
  if (STYLE_FUNCTION.test(settings) || mayHoldYamlAlias(settings)) {
    return true;
  }
  // Mermaid takes a `;` out of a style, in some diagram types.
  if (
    [text, text.replace(/;/g, '')].some(
      (css) => LOADING_CSS.test(unescaped(css)) || SPLIT_BY_COMMENT.test(css),
    )
  ) {
    return true;
  }
  if (HTML_IMAGE.test(text) || (HTML_TAG.test(text) && LOADING_ATTRIBUTE.test(text))) {
    return true;
  }
  if (/^\s*sequenceDiagram/m.test(text) && ACTOR_DATA.test(text)) {
    return true;
  }
  return text.split('\n').some((line) => {
    if (LINK_LINE.test(line) && (URL_TOKEN.test(line) || /\bicon\b/i.test(line))) {
      return true;
    }
    return STYLE_LINE.test(line) && STYLE_FUNCTION.test(line);
  });
}

/**
 * The text to hand to mermaid for `source`, or null when it stays code: it could make the browser
 * load something, it could hold the page (mermaid-limits.ts), or it is not clear how mermaid
 * would read it.
 */
export function drawableText(source: string): string | null {
  const text = normalized(withoutWebLinks(normalized(source)));
  const body = text.replace(FRONT_MATTER, '').trimStart();
  if (
    // Mermaid does the same to it once more: that must change nothing.
    normalized(text) !== text ||
    text.includes('%%{') ||
    (text.startsWith('---') &&
      (!FRONT_MATTER.test(text) || text.match(/^\s*---/gm)?.length !== 2)) ||
    isSlowToEncode(body)
  ) {
    return null;
  }
  const parsed = encoded(body);
  return isUnsafe(text) || isUnsafe(parsed) || isTooLargeDiagram(body) || isTooLargeDiagram(parsed)
    ? null
    : text;
}
