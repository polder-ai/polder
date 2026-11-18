/**
 * Brand palette math (ADR 0012): WCAG 2.2 contrast ratios, OKLCH conversion, the neutral scale
 * derived from the accent, the contrast gate for the brand colors, and the nearest passing tone.
 *
 * Pure and dependency-free, so the web app and the gateway apply the same gate. The file exists
 * twice, byte for byte: apps/web/src/app/services/palette.util.ts (the settings page and
 * BrandingService) and apps/api/src/common/palette.ts (PUT /api/settings re-validates). The
 * gateway's palette.spec.ts fails when the copies differ, and both specs run the shared vectors
 * in apps/web/src/app/services/palette.vectors.json. Edit one copy, then copy it over the other.
 *
 * The gate, per theme (WCAG 2.2 AA; 4.5:1 for text, 3:1 for user interface components):
 *   - the accent as text on --pl-bg, --pl-bg-muted and --pl-hover: 4.5:1;
 *   - the text on an accent-filled button (white or a near-black, whichever passes): 4.5:1;
 *   - the focus ring (the accent) against --pl-bg: 3:1;
 *   - the secondary color as text on --pl-bg: 4.5:1.
 * The backgrounds are the neutrals derived from that theme's accent (deriveNeutrals), so the
 * gate checks what the browser will paint. Ratios are compared unrounded, as WCAG requires.
 */

export type PaletteTheme = 'light' | 'dark';
export type PaletteRole = 'accent' | 'secondary';

export const PALETTE_THEMES: readonly PaletteTheme[] = ['light', 'dark'];
export const PALETTE_ROLES: readonly PaletteRole[] = ['accent', 'secondary'];

/** The two brand colors of one theme, `#rrggbb`. */
export interface ThemeColors {
  accent: string;
  secondary: string;
}

export type PaletteColors = Record<PaletteTheme, ThemeColors>;

/** WCAG 2.2 AA minimum for text (1.4.3). */
export const WCAG_TEXT_MIN = 4.5;
/** WCAG 2.2 AA minimum for user interface components such as a focus ring (1.4.11). */
export const WCAG_UI_MIN = 3;

/** The neutral scale of one theme: surfaces, borders and text, `#rrggbb`. */
export interface Neutrals {
  /** --pl-bg: the page. */
  bg: string;
  /** --pl-bg-muted: panels, the sidebar, code blocks. */
  bgMuted: string;
  /** --pl-hover: a hovered or selected row. */
  hover: string;
  /** --pl-border. */
  border: string;
  /** --pl-fg: body text. */
  fg: string;
  /** --pl-fg-muted: secondary text. */
  fgMuted: string;
  /** The dark text candidate on an accent fill (ink). */
  ink: string;
  /** The darkest text candidate on an accent fill, when ink is not enough. */
  nearBlack: string;
}

/** The built-in palette: the brand green and an amber that reads as text on both themes. */
export const DEFAULT_PALETTE: Readonly<PaletteColors> = {
  light: { accent: '#2a7354', secondary: '#7a5810' },
  dark: { accent: '#9ad3a9', secondary: '#e3c26b' },
};

/**
 * The neutrals of tokens.css for the default accent: green-tinted, low chroma. Any other accent
 * rotates them to its own hue and scales their chroma by its own (deriveNeutrals).
 */
export const BASE_NEUTRALS: Readonly<Record<PaletteTheme, Readonly<Neutrals>>> = {
  light: {
    bg: '#fafbf8',
    bgMuted: '#f1f4ef',
    hover: '#e8ede6',
    border: '#d9e1d6',
    fg: '#1e3d31',
    fgMuted: '#4d6158',
    ink: '#1e3d31',
    nearBlack: '#111a16',
  },
  dark: {
    bg: '#111a16',
    bgMuted: '#17221d',
    hover: '#1e2b25',
    border: '#2b3b33',
    fg: '#e6eee9',
    fgMuted: '#a8bab0',
    ink: '#1e3d31',
    nearBlack: '#111a16',
  },
};

const WHITE = '#ffffff';
const HEX_COLOR = /^#[0-9a-f]{6}$/i;
/** Below this OKLCH chroma a color counts as grey: its hue means nothing. */
const ACHROMATIC = 0.002;
/** Lightness step of the nearest-tone search, in OKLCH L (0 to 1). */
const TONE_STEP = 0.0025;
/** Steps in the whole lightness range (0 to 1) of the nearest-tone search. */
const TONE_STEPS = Math.floor(1 / TONE_STEP);
/**
 * The nearest-tone search first probes every this-many steps (16 x TONE_STEP = 0.04 L) to find
 * where a direction starts to pass, then scans the steps before that probe one by one. Most
 * steps never need a contrast check, and the answer is the same as with a step-by-step walk.
 */
const TONE_COARSE_STEPS = 16;

export interface Oklch {
  /** Lightness, 0 to 1. */
  l: number;
  /** Chroma, 0 and up. */
  c: number;
  /** Hue in degrees, 0 to 360; 0 for a grey. */
  h: number;
}

export function isHexColor(value: unknown): value is string {
  return typeof value === 'string' && HEX_COLOR.test(value);
}

/** The three sRGB channels of `#rrggbb`, 0 to 1. Throws on anything else. */
function channels(hex: string): [number, number, number] {
  if (!isHexColor(hex)) throw new Error(`not a #rrggbb color: ${String(hex).slice(0, 20)}`);
  return [0, 1, 2].map((i) => parseInt(hex.slice(1 + i * 2, 3 + i * 2), 16) / 255) as [
    number,
    number,
    number,
  ];
}

function toLinear(c: number): number {
  return c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
}

function fromLinear(c: number): number {
  return c <= 0.0031308 ? 12.92 * c : 1.055 * c ** (1 / 2.4) - 0.055;
}

/** WCAG 2.2 relative luminance of `#rrggbb`. */
export function relativeLuminance(hex: string): number {
  const [r, g, b] = channels(hex).map(toLinear) as [number, number, number];
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
}

/** WCAG 2.2 contrast ratio of two `#rrggbb` colors, 1 to 21, unrounded. */
export function contrastRatio(a: string, b: string): number {
  const [hi, lo] = [relativeLuminance(a), relativeLuminance(b)].sort((x, y) => y - x) as [
    number,
    number,
  ];
  return (hi + 0.05) / (lo + 0.05);
}

/** A ratio for display: two decimals, rounded down, so a failing ratio never reads as passing. */
export function formatRatio(ratio: number): string {
  return (Math.floor(ratio * 100 + 1e-9) / 100).toFixed(2);
}

/** `#rrggbb` in OKLCH (Björn Ottosson's OKLab, polar form). */
export function hexToOklch(hex: string): Oklch {
  const [r, g, b] = channels(hex).map(toLinear) as [number, number, number];
  const l = Math.cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b);
  const m = Math.cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b);
  const s = Math.cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b);
  const L = 0.2104542553 * l + 0.793617785 * m - 0.0040720468 * s;
  const A = 1.9779984951 * l - 2.428592205 * m + 0.4505937099 * s;
  const B = 0.0259040371 * l + 0.7827717662 * m - 0.808675766 * s;
  const c = Math.hypot(A, B);
  const h = c < ACHROMATIC ? 0 : ((Math.atan2(B, A) * 180) / Math.PI + 360) % 360;
  return { l: L, c, h };
}

/** Linear sRGB of an OKLCH color, possibly out of gamut. */
function oklchToLinear({ l, c, h }: Oklch): [number, number, number] {
  const rad = (h * Math.PI) / 180;
  const A = c * Math.cos(rad);
  const B = c * Math.sin(rad);
  const l3 = (l + 0.3963377774 * A + 0.2158037573 * B) ** 3;
  const m3 = (l - 0.1055613458 * A - 0.0638541728 * B) ** 3;
  const s3 = (l - 0.0894841775 * A - 1.291485548 * B) ** 3;
  return [
    4.0767416621 * l3 - 3.3077115913 * m3 + 0.2309699292 * s3,
    -1.2684380046 * l3 + 2.6097574011 * m3 - 0.3413193965 * s3,
    -0.0041960863 * l3 - 0.7034186147 * m3 + 1.707614701 * s3,
  ];
}

function inGamut(rgb: readonly number[]): boolean {
  return rgb.every((v) => v >= -1e-7 && v <= 1 + 1e-7);
}

/**
 * The `#rrggbb` of an OKLCH color. Out of the sRGB gamut, the chroma is lowered (same lightness
 * and hue) until it fits.
 */
export function oklchToHex(color: Oklch): string {
  const l = Math.min(1, Math.max(0, color.l));
  let rgb = oklchToLinear({ ...color, l });
  if (!inGamut(rgb)) {
    let lo = 0;
    let hi = color.c;
    for (let i = 0; i < 24; i++) {
      const mid = (lo + hi) / 2;
      if (inGamut(oklchToLinear({ l, c: mid, h: color.h }))) lo = mid;
      else hi = mid;
    }
    rgb = oklchToLinear({ l, c: lo, h: color.h });
  }
  return `#${rgb
    .map((v) => Math.round(Math.min(1, Math.max(0, fromLinear(Math.max(0, v)))) * 255))
    .map((v) => v.toString(16).padStart(2, '0'))
    .join('')}`;
}

/**
 * The neutrals of `theme` for `accent`: each value of BASE_NEUTRALS keeps its lightness, turns
 * by the hue difference between `accent` and the default accent, and scales its chroma by
 * theirs (never above the base). The default accent gives BASE_NEUTRALS exactly; a grey accent
 * gives plain greys.
 */
export function deriveNeutrals(theme: PaletteTheme, accent: string): Neutrals {
  const base = BASE_NEUTRALS[theme];
  if (accent.toLowerCase() === DEFAULT_PALETTE[theme].accent) return { ...base };
  const ref = hexToOklch(DEFAULT_PALETTE[theme].accent);
  const own = hexToOklch(accent.toLowerCase());
  const scale = Math.min(1, own.c / ref.c);
  const turn = own.c < ACHROMATIC ? 0 : own.h - ref.h;
  const derive = (hex: string): string => {
    const n = hexToOklch(hex);
    return oklchToHex({ l: n.l, c: n.c * scale, h: (n.h + turn + 360) % 360 });
  };
  return Object.fromEntries(
    Object.entries(base).map(([name, hex]) => [name, derive(hex)]),
  ) as unknown as Neutrals;
}

/**
 * The text color on an accent fill: white or ink, whichever contrasts more (white on a tie);
 * when that one stays below 4.5:1, the best of white, ink and the near-black.
 */
export function textColorOn(fill: string, neutrals: Neutrals): string {
  const best = (candidates: string[]): string =>
    candidates.reduce((a, b) => (contrastRatio(fill, b) > contrastRatio(fill, a) ? b : a));
  const first = best([WHITE, neutrals.ink]);
  return contrastRatio(fill, first) >= WCAG_TEXT_MIN
    ? first
    : best([first, WHITE, neutrals.nearBlack]);
}

export type ContrastCheckId =
  | 'accentOnBg'
  | 'accentOnBgMuted'
  | 'accentOnHover'
  | 'textOnAccent'
  | 'focusRing'
  | 'secondaryOnBg';

export interface ContrastCheck {
  id: ContrastCheckId;
  /** The brand color the check is about: the one to change when it fails. */
  role: PaletteRole;
  /** Foreground and background as painted. */
  fg: string;
  bg: string;
  /** Unrounded. */
  ratio: number;
  min: number;
  pass: boolean;
}

export interface ThemeReport {
  theme: PaletteTheme;
  colors: ThemeColors;
  neutrals: Neutrals;
  /** The text color on an accent fill (--pl-on-accent). */
  onAccent: string;
  checks: ContrastCheck[];
  pass: boolean;
}

/** What each check means, for the gateway's English field errors. */
const CHECK_TEXT: Record<ContrastCheckId, string> = {
  accentOnBg: 'as text on the page background',
  accentOnBgMuted: 'as text on the muted background',
  accentOnHover: 'as text on the hover background',
  textOnAccent: 'for the text on an accent button',
  focusRing: 'as the focus ring on the page background',
  secondaryOnBg: 'as text on the page background',
};

/** The contrast gate of one theme. `colors` must be `#rrggbb`. */
export function checkTheme(theme: PaletteTheme, colors: ThemeColors): ThemeReport {
  const accent = colors.accent.toLowerCase();
  const secondary = colors.secondary.toLowerCase();
  const neutrals = deriveNeutrals(theme, accent);
  const onAccent = textColorOn(accent, neutrals);
  const check = (
    id: ContrastCheckId,
    role: PaletteRole,
    fg: string,
    bg: string,
    min: number,
  ): ContrastCheck => {
    const ratio = contrastRatio(fg, bg);
    return { id, role, fg, bg, ratio, min, pass: ratio >= min };
  };
  const checks = [
    check('accentOnBg', 'accent', accent, neutrals.bg, WCAG_TEXT_MIN),
    check('accentOnBgMuted', 'accent', accent, neutrals.bgMuted, WCAG_TEXT_MIN),
    check('accentOnHover', 'accent', accent, neutrals.hover, WCAG_TEXT_MIN),
    check('textOnAccent', 'accent', onAccent, accent, WCAG_TEXT_MIN),
    check('focusRing', 'accent', accent, neutrals.bg, WCAG_UI_MIN),
    check('secondaryOnBg', 'secondary', secondary, neutrals.bg, WCAG_TEXT_MIN),
  ];
  return {
    theme,
    colors: { accent, secondary },
    neutrals,
    onAccent,
    checks,
    pass: checks.every((c) => c.pass),
  };
}

/** The checks of `role` in `report` that fail. */
export function failingChecks(report: ThemeReport, role: PaletteRole): ContrastCheck[] {
  return report.checks.filter((c) => c.role === role && !c.pass);
}

/**
 * The closest tone of `colors[role]` (same OKLCH hue and chroma, as far as the gamut allows,
 * other lightness) whose checks all pass in `theme`, with the other color unchanged. The color
 * itself when it already passes; null if no lightness passes (not expected: black and white
 * always do for one of the two).
 *
 * The tone is the first passing step of TONE_STEP going down or up, the downward one on a tie.
 * Each direction is searched coarse then fine (TONE_COARSE_STEPS), and a color is checked once.
 */
export function nearestPassingTone(
  theme: PaletteTheme,
  colors: ThemeColors,
  role: PaletteRole,
): string | null {
  const known = new Map<string, boolean>();
  const passes = (candidate: string): boolean => {
    let result = known.get(candidate);
    if (result === undefined) {
      result =
        failingChecks(checkTheme(theme, { ...colors, [role]: candidate }), role).length === 0;
      known.set(candidate, result);
    }
    return result;
  };
  const original = colors[role].toLowerCase();
  if (passes(original)) return original;
  const start = hexToOklch(original);
  const lightness = (sign: number, step: number): number => start.l + sign * step * TONE_STEP;
  /** The tone `step` steps from the start when it passes; null when it fails or is out of range. */
  const passingTone = (sign: number, step: number): string | null => {
    const candidate = oklchToHex({ ...start, l: lightness(sign, step) });
    return candidate !== original && passes(candidate) ? candidate : null;
  };
  /** The last step in range in one direction, at most `limit`. */
  const lastStep = (sign: number, limit: number): number => {
    const room = sign < 0 ? start.l : 1 - start.l;
    let last = Math.min(limit, TONE_STEPS, Math.floor(room / TONE_STEP) + 1);
    while (last > 0 && (lightness(sign, last) < 0 || lightness(sign, last) > 1)) last--;
    return last;
  };
  /** The first passing step in one direction, up to `limit`: probe coarse, then scan fine. */
  const search = (sign: number, limit: number): { step: number; tone: string } | null => {
    const last = lastStep(sign, limit);
    let before = 0;
    while (before < last) {
      const probe = Math.min(before + TONE_COARSE_STEPS, last);
      const found = passingTone(sign, probe);
      if (found !== null) {
        for (let step = before + 1; step < probe; step++) {
          const tone = passingTone(sign, step);
          if (tone !== null) return { step, tone };
        }
        return { step: probe, tone: found };
      }
      before = probe;
    }
    return null;
  };
  const down = search(-1, TONE_STEPS);
  const up = search(1, down === null ? TONE_STEPS : down.step - 1);
  return (up ?? down)?.tone ?? null;
}

/** The settings key of a brand color. */
export function colorSettingKey(theme: PaletteTheme, role: PaletteRole): string {
  return `branding.colors.${theme}.${role}`;
}

/**
 * The gate as field errors, keyed by settings key (`branding.colors.<theme>.<role>`), for the
 * themes in `themes`; empty when everything passes. English, for the gateway's 400 body.
 */
export function contrastFieldErrors(
  colors: PaletteColors,
  themes: readonly PaletteTheme[] = PALETTE_THEMES,
): Record<string, string> {
  const errors: Record<string, string> = {};
  for (const theme of themes) {
    const report = checkTheme(theme, colors[theme]);
    for (const role of PALETTE_ROLES) {
      const failing = failingChecks(report, role);
      if (failing.length === 0) continue;
      const reasons = failing.map(
        (c) => `${formatRatio(c.ratio)}:1 ${CHECK_TEXT[c.id]} (needs ${c.min}:1)`,
      );
      errors[colorSettingKey(theme, role)] =
        `fails the WCAG 2.2 AA contrast in the ${theme} theme: ${reasons.join('; ')}`;
    }
  }
  return errors;
}
