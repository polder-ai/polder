/**
 * Logo processing in the browser (ADR 0012): the gateway never decodes an image, so the
 * browser checks the chosen file, draws it on a canvas, and sends one PNG per LogoVariant.
 *
 *   - readLogoFile: the file must be a PNG (its signature, not its name or type), at most
 *     LOGO_INPUT_MAX_BYTES and LOGO_INPUT_MAX_SIDE pixels. Decoded with createImageBitmap, so no
 *     `blob:` URL is needed (the gateway's CSP allows images from 'self' and data: only).
 *   - planVariants / renderLogoSet: the set. `logo` keeps the aspect ratio and shrinks to at
 *     most LOGO_MAX_SIDE on its longest side (never enlarged); every icon is a square of its
 *     LOGO_ICON_SIZES size with the logo centered and contained: the favicons edge to edge, the
 *     `any` icons with a small margin on transparency, the apple-touch icon on an opaque
 *     background (iOS fills transparency with black), and the maskable icon on an opaque
 *     background inside the safe zone (the circle of 80% diameter a launcher may cut to).
 *   - proposePalette: brand colors from the logo's pixels with
 *     `@material/material-color-utilities` (quantize, score, HCT tones 40 and 80), then moved
 *     to the nearest tone that passes the contrast gate of palette.util.ts in each theme. A
 *     theme that still fails (not expected) gets the default palette, so a proposal always
 *     passes checkTheme.
 *
 * Drawing goes through a SurfaceFactory, so specs can count and measure without a canvas.
 */

import {
  Hct,
  QuantizerCelebi,
  Score,
  argbFromRgb,
  hexFromArgb,
} from '@material/material-color-utilities';
import {
  LOGO_ICON_SIZES,
  LOGO_MAX_SIDE,
  LOGO_VARIANTS,
  type LogoVariant,
} from '@polder-ai/shared-types';

import {
  DEFAULT_PALETTE,
  PALETTE_THEMES,
  type PaletteColors,
  type PaletteTheme,
  type ThemeColors,
  checkTheme,
  contrastRatio,
  nearestPassingTone,
} from '../../services/palette.util';

/** The largest file the page accepts to process. */
export const LOGO_INPUT_MAX_BYTES = 10 * 1024 * 1024;
/** The largest width or height of the chosen image, before scaling. */
export const LOGO_INPUT_MAX_SIDE = 8192;
/** The longest side of the copy the palette is taken from. */
const SAMPLE_SIDE = 128;
/** Pixels with less alpha than this do not count for the palette. */
const MIN_ALPHA = 128;
/** Colors the quantizer reduces the sample to. */
const QUANTIZE_COLORS = 128;
/** HCT tone of the proposed brand colors per theme (Material's primary 40 and 80). */
const TONES: Readonly<Record<PaletteTheme, number>> = { light: 40, dark: 80 };
/** A second logo color closer in hue than this is not a second color. */
const MIN_HUE_DISTANCE = 30;
/** Hue turn of the secondary color when the logo has only one color. */
const SECONDARY_TURN = 60;
/** Background candidates of the opaque icons. */
const LIGHT_PLATE = '#ffffff';
const DARK_PLATE = '#1a1a1a';
/** The maskable icon's safe zone: a centered circle of 80% diameter; its inscribed square. */
const MASKABLE_SAFE = 0.8 / Math.SQRT2;
const PNG_SIGNATURE = [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a];

export type LogoFileError = 'notPng' | 'tooLarge' | 'tooManyPixels' | 'unreadable';

/** A reason the chosen file cannot be used; `code` names its text (admin.settings.logo.errors). */
export class LogoFileProblem extends Error {
  constructor(readonly code: LogoFileError) {
    super(code);
    this.name = 'LogoFileProblem';
  }
}

/** What can be drawn: an ImageBitmap in the app, any sized stand-in in a spec. */
export interface LogoSource {
  readonly width: number;
  readonly height: number;
}

/** One canvas to draw on. */
export interface Surface {
  readonly ctx: CanvasRenderingContext2D;
  toBlob(): Promise<Blob>;
}

export type SurfaceFactory = (width: number, height: number) => Surface;

/** A real canvas. */
export const canvasSurface: SurfaceFactory = (width, height) => {
  const canvas = document.createElement('canvas');
  canvas.width = width;
  canvas.height = height;
  const ctx = canvas.getContext('2d');
  if (ctx === null) throw new LogoFileProblem('unreadable');
  return {
    ctx,
    toBlob: () =>
      new Promise<Blob>((resolve, reject) =>
        canvas.toBlob(
          (blob) => (blob ? resolve(blob) : reject(new LogoFileProblem('unreadable'))),
          'image/png',
        ),
      ),
  };
};

/** Where and how one variant is drawn. */
export interface VariantPlan {
  variant: LogoVariant;
  width: number;
  height: number;
  /** The logo's box inside the canvas. */
  x: number;
  y: number;
  w: number;
  h: number;
  /** An opaque fill behind the logo, or null for transparency. */
  background: string | null;
}

/** `width` x `height` scaled to fit `maxW` x `maxH`, never enlarged, at least 1 x 1. */
export function fitWithin(
  width: number,
  height: number,
  maxW: number,
  maxH: number,
): { w: number; h: number } {
  const scale = Math.min(1, maxW / width, maxH / height);
  return {
    w: Math.max(1, Math.round(width * scale)),
    h: Math.max(1, Math.round(height * scale)),
  };
}

/** `width` x `height` contained in a centered square box of `inner` in a `side` canvas. */
function contain(
  width: number,
  height: number,
  side: number,
  inner: number,
): { x: number; y: number; w: number; h: number } {
  const scale = inner / Math.max(width, height);
  const w = Math.max(1, Math.round(width * scale));
  const h = Math.max(1, Math.round(height * scale));
  return { x: Math.round((side - w) / 2), y: Math.round((side - h) / 2), w, h };
}

/** The share of an icon's side the logo may cover, and whether the icon is opaque. */
const ICON_RULES: Readonly<
  Record<Exclude<LogoVariant, 'logo'>, { inner: number; opaque: boolean }>
> = {
  'favicon-16': { inner: 1, opaque: false },
  'favicon-32': { inner: 1, opaque: false },
  'apple-touch-icon': { inner: 0.8, opaque: true },
  'icon-192': { inner: 0.9, opaque: false },
  'icon-512': { inner: 0.9, opaque: false },
  'icon-maskable-512': { inner: MASKABLE_SAFE, opaque: true },
};

/** The plan of every variant for a `width` x `height` logo; `background` fills opaque icons. */
export function planVariants(width: number, height: number, background: string): VariantPlan[] {
  return LOGO_VARIANTS.map((variant) => {
    if (variant === 'logo') {
      const { w, h } = fitWithin(width, height, LOGO_MAX_SIDE, LOGO_MAX_SIDE);
      return { variant, width: w, height: h, x: 0, y: 0, w, h, background: null };
    }
    const side = LOGO_ICON_SIZES[variant];
    const rule = ICON_RULES[variant];
    return {
      variant,
      width: side,
      height: side,
      ...contain(width, height, side, Math.floor(side * rule.inner)),
      background: rule.opaque ? background : null,
    };
  });
}

/** Draws and encodes every variant. */
export async function renderLogoSet(
  source: LogoSource,
  background: string,
  surface: SurfaceFactory = canvasSurface,
): Promise<Map<LogoVariant, Blob>> {
  const set = new Map<LogoVariant, Blob>();
  for (const plan of planVariants(source.width, source.height, background)) {
    const { ctx, toBlob } = surface(plan.width, plan.height);
    ctx.imageSmoothingEnabled = true;
    ctx.imageSmoothingQuality = 'high';
    if (plan.background !== null) {
      ctx.fillStyle = plan.background;
      ctx.fillRect(0, 0, plan.width, plan.height);
    }
    ctx.drawImage(source as CanvasImageSource, plan.x, plan.y, plan.w, plan.h);
    set.set(plan.variant, await toBlob());
  }
  return set;
}

/** The logo's visible pixels as ARGB, from a small copy (at most SAMPLE_SIDE on a side). */
export function samplePixels(
  source: LogoSource,
  surface: SurfaceFactory = canvasSurface,
): number[] {
  const { w, h } = fitWithin(source.width, source.height, SAMPLE_SIDE, SAMPLE_SIDE);
  const { ctx } = surface(w, h);
  ctx.drawImage(source as CanvasImageSource, 0, 0, w, h);
  return visiblePixels(ctx.getImageData(0, 0, w, h).data);
}

/** RGBA bytes as opaque ARGB colors, skipping pixels with alpha below MIN_ALPHA. */
export function visiblePixels(rgba: ArrayLike<number>): number[] {
  const pixels: number[] = [];
  for (let i = 0; i + 3 < rgba.length; i += 4) {
    if ((rgba[i + 3] as number) < MIN_ALPHA) continue;
    pixels.push(argbFromRgb(rgba[i] as number, rgba[i + 1] as number, rgba[i + 2] as number));
  }
  return pixels;
}

/** The opaque icons' background: white, or a near-black when the logo itself is light. */
export function iconBackground(pixels: readonly number[]): string {
  if (pixels.length === 0) return LIGHT_PLATE;
  let r = 0;
  let g = 0;
  let b = 0;
  for (const p of pixels) {
    r += (p >> 16) & 0xff;
    g += (p >> 8) & 0xff;
    b += p & 0xff;
  }
  const n = pixels.length;
  const mean = hexFromArgb(argbFromRgb(Math.round(r / n), Math.round(g / n), Math.round(b / n)));
  return contrastRatio(mean, LIGHT_PLATE) >= contrastRatio(mean, DARK_PLATE)
    ? LIGHT_PLATE
    : DARK_PLATE;
}

/** Hue and chroma of the two proposal colors. */
interface Seeds {
  accent: { hue: number; chroma: number };
  secondary: { hue: number; chroma: number } | null;
}

/** The colors to start from: the best-scored logo color and a second one, if the logo has one. */
function seedsOf(pixels: readonly number[]): Seeds {
  const counts = QuantizerCelebi.quantize([...pixels], QUANTIZE_COLORS);
  // A fallback the logo cannot produce (alpha 0): Score returns it when nothing is colorful.
  const none = 0x00000000;
  const ranked = Score.score(counts, { desired: 4, filter: true, fallbackColorARGB: none });
  if (ranked.length === 0 || ranked[0] === none) {
    // A grey or near-white logo: a grey accent in the hue of its most common color.
    const common = [...counts.entries()].sort((a, b) => b[1] - a[1])[0]?.[0] ?? 0xff808080;
    return { accent: { hue: Hct.fromInt(common).hue, chroma: 0 }, secondary: null };
  }
  const first = Hct.fromInt(ranked[0] as number);
  const second = ranked
    .slice(1)
    .map((c) => Hct.fromInt(c))
    .find((c) => hueDistance(c.hue, first.hue) >= MIN_HUE_DISTANCE);
  return {
    accent: { hue: first.hue, chroma: first.chroma },
    secondary: second
      ? { hue: second.hue, chroma: second.chroma }
      : { hue: (first.hue + SECONDARY_TURN) % 360, chroma: first.chroma },
  };
}

function hueDistance(a: number, b: number): number {
  const d = Math.abs(a - b) % 360;
  return d > 180 ? 360 - d : d;
}

function toneHex(hue: number, chroma: number, tone: number): string {
  return hexFromArgb(Hct.from(hue, chroma, tone).toInt()).toLowerCase();
}

/**
 * Brand colors for both themes from the logo's visible ARGB pixels (samplePixels). Every theme
 * of the result passes checkTheme; without pixels it is the default palette.
 */
export function proposePalette(pixels: readonly number[]): PaletteColors {
  const fallback = structuredClone(DEFAULT_PALETTE) as PaletteColors;
  if (pixels.length === 0) return fallback;
  const seeds = seedsOf(pixels);
  const result = {} as PaletteColors;
  for (const theme of PALETTE_THEMES) {
    const tone = TONES[theme];
    const defaults = DEFAULT_PALETTE[theme];
    const accentSeed = toneHex(seeds.accent.hue, seeds.accent.chroma, tone);
    const accent =
      nearestPassingTone(theme, { ...defaults, accent: accentSeed }, 'accent') ?? defaults.accent;
    const secondarySeed = seeds.secondary
      ? toneHex(seeds.secondary.hue, seeds.secondary.chroma, tone)
      : defaults.secondary;
    const secondary =
      nearestPassingTone(theme, { accent, secondary: secondarySeed }, 'secondary') ??
      defaults.secondary;
    const colors: ThemeColors = { accent, secondary };
    result[theme] = checkTheme(theme, colors).pass ? colors : { ...defaults };
  }
  return result;
}

/** True when `bytes` start with the PNG signature. */
export function hasPngSignature(bytes: Uint8Array): boolean {
  return PNG_SIGNATURE.every((b, i) => bytes[i] === b);
}

/**
 * The chosen file decoded, after the checks of the module docstring; throws a LogoFileProblem.
 * `decode` is createImageBitmap in the app.
 */
export async function readLogoFile(
  file: Blob,
  decode: (blob: Blob) => Promise<ImageBitmap> = (blob) => createImageBitmap(blob),
): Promise<ImageBitmap> {
  if (file.size > LOGO_INPUT_MAX_BYTES) throw new LogoFileProblem('tooLarge');
  const head = new Uint8Array(await file.slice(0, PNG_SIGNATURE.length).arrayBuffer());
  if (!hasPngSignature(head)) throw new LogoFileProblem('notPng');
  let bitmap: ImageBitmap;
  try {
    bitmap = await decode(file);
  } catch {
    throw new LogoFileProblem('unreadable');
  }
  if (bitmap.width > LOGO_INPUT_MAX_SIDE || bitmap.height > LOGO_INPUT_MAX_SIDE) {
    bitmap.close();
    throw new LogoFileProblem('tooManyPixels');
  }
  return bitmap;
}

/** A chosen logo, ready to upload. */
export interface ProcessedLogo {
  /** One PNG per variant. */
  files: Map<LogoVariant, Blob>;
  /** Brand colors that pass the gate in both themes. */
  proposal: PaletteColors;
  /** `data:` URLs of the logo, the 32-pixel favicon and the maskable icon. */
  previews: { logo: string; favicon: string; maskable: string };
}

/** Checks, decodes and draws `file`, and proposes a palette (throws a LogoFileProblem). */
export async function processLogo(file: Blob): Promise<ProcessedLogo> {
  const bitmap = await readLogoFile(file);
  try {
    const pixels = samplePixels(bitmap);
    const files = await renderLogoSet(bitmap, iconBackground(pixels));
    const preview = (variant: LogoVariant): Promise<string> =>
      dataUrlOf(files.get(variant) as Blob);
    return {
      files,
      proposal: proposePalette(pixels),
      previews: {
        logo: await preview('logo'),
        favicon: await preview('favicon-32'),
        maskable: await preview('icon-maskable-512'),
      },
    };
  } finally {
    bitmap.close();
  }
}

/** `blob` as a `data:` URL, for a preview the CSP allows. */
export function dataUrlOf(blob: Blob): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result));
    reader.onerror = () => reject(reader.error ?? new Error('read failed'));
    reader.readAsDataURL(blob);
  });
}
