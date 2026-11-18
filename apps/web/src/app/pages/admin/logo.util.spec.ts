/**
 * Logo processing in the browser: the size of every variant, where the logo sits in each
 * icon (the maskable one inside the safe zone), the opaque backgrounds, the palette proposal
 * (which must pass the contrast gate in both themes, also for colors that are hard to read
 * such as pure yellow or a near-white logo), and the checks on the chosen file. Drawing uses a
 * recording stand-in for the canvas, so no real canvas is needed.
 */

import { LOGO_ICON_SIZES, LOGO_VARIANTS, type LogoVariant } from '@polder-ai/shared-types';

import {
  DEFAULT_PALETTE,
  PALETTE_THEMES,
  checkTheme,
  hexToOklch,
} from '../../services/palette.util';
import {
  LOGO_INPUT_MAX_BYTES,
  LogoFileProblem,
  type Surface,
  type SurfaceFactory,
  fitWithin,
  hasPngSignature,
  iconBackground,
  planVariants,
  proposePalette,
  readLogoFile,
  renderLogoSet,
  samplePixels,
  visiblePixels,
} from './logo.util';

const PNG_HEAD = [0x89, 0x50, 0x4e, 0x47, 0x0d, 0x0a, 0x1a, 0x0a];

/** `count` opaque pixels of `rgb` (0xrrggbb) as ARGB. */
function solid(rgb: number, count = 400): number[] {
  return Array.from({ length: count }, () => (0xff000000 | rgb) >>> 0);
}

interface Recorded {
  width: number;
  height: number;
  fills: string[];
  draws: [number, number, number, number][];
}

/** A SurfaceFactory that records every canvas and call; getImageData returns `rgba`. */
function recorder(rgba: Uint8ClampedArray = new Uint8ClampedArray()): {
  factory: SurfaceFactory;
  surfaces: Recorded[];
} {
  const surfaces: Recorded[] = [];
  const factory: SurfaceFactory = (width, height) => {
    const rec: Recorded = { width, height, fills: [], draws: [] };
    surfaces.push(rec);
    const ctx = {
      fillStyle: '',
      imageSmoothingEnabled: false,
      imageSmoothingQuality: 'low',
      fillRect(): void {
        rec.fills.push(String(this.fillStyle));
      },
      drawImage(_src: unknown, x: number, y: number, w: number, h: number): void {
        rec.draws.push([x, y, w, h]);
      },
      getImageData: () => ({ data: rgba }),
    };
    const surface: Surface = {
      ctx: ctx as unknown as CanvasRenderingContext2D,
      toBlob: async () => new Blob([`${width}x${height}`], { type: 'image/png' }),
    };
    return surface;
  };
  return { factory, surfaces };
}

describe('fitWithin', () => {
  it('shrinks to fit and never enlarges', () => {
    expect(fitWithin(2000, 500, 1024, 1024)).toEqual({ w: 1024, h: 256 });
    expect(fitWithin(300, 80, 1024, 1024)).toEqual({ w: 300, h: 80 });
    expect(fitWithin(5000, 1, 1024, 1024)).toEqual({ w: 1024, h: 1 });
  });
});

describe('planVariants', () => {
  it('makes every variant at its size: icons square, the logo at most 1024 on its longest side', () => {
    const plans = planVariants(2000, 500, '#ffffff');
    expect(plans.map((p) => p.variant)).toEqual([...LOGO_VARIANTS]);
    for (const plan of plans) {
      if (plan.variant === 'logo') {
        expect([plan.width, plan.height]).toEqual([1024, 256]);
      } else {
        const side = LOGO_ICON_SIZES[plan.variant];
        expect([plan.width, plan.height]).toEqual([side, side]);
      }
      // The logo stays inside its canvas.
      expect(plan.x).toBeGreaterThanOrEqual(0);
      expect(plan.y).toBeGreaterThanOrEqual(0);
      expect(plan.x + plan.w).toBeLessThanOrEqual(plan.width);
      expect(plan.y + plan.h).toBeLessThanOrEqual(plan.height);
    }
  });

  it('keeps a small logo at its own size', () => {
    const logo = planVariants(300, 80, '#ffffff').find((p) => p.variant === 'logo');
    expect(logo).toMatchObject({ width: 300, height: 80, w: 300, h: 80 });
  });

  it('centers the logo and keeps its aspect ratio in the icons', () => {
    const favicon = planVariants(400, 100, '#ffffff').find((p) => p.variant === 'favicon-32');
    expect(favicon).toMatchObject({ x: 0, y: 12, w: 32, h: 8 });
  });

  it('puts the maskable logo inside the safe zone, on an opaque background', () => {
    for (const [w, h] of [
      [512, 512],
      [1000, 200],
      [100, 900],
    ]) {
      const plan = planVariants(w as number, h as number, '#1a1a1a').find(
        (p) => p.variant === 'icon-maskable-512',
      ) as ReturnType<typeof planVariants>[number];
      expect(plan.background).toBe('#1a1a1a');
      // Every corner of the logo's box within the circle of 80% diameter.
      const r = 0.4 * 512;
      for (const [cx, cy] of [
        [plan.x, plan.y],
        [plan.x + plan.w, plan.y],
        [plan.x, plan.y + plan.h],
        [plan.x + plan.w, plan.y + plan.h],
      ]) {
        expect(Math.hypot((cx as number) - 256, (cy as number) - 256)).toBeLessThanOrEqual(r + 1);
      }
    }
  });

  it('fills only the apple-touch and maskable icons', () => {
    const opaque = planVariants(64, 64, '#ffffff')
      .filter((p) => p.background !== null)
      .map((p) => p.variant);
    expect(opaque).toEqual(['apple-touch-icon', 'icon-maskable-512']);
  });
});

describe('renderLogoSet', () => {
  it('draws one canvas per variant at its size and encodes each', async () => {
    const { factory, surfaces } = recorder();
    const set = await renderLogoSet({ width: 1600, height: 400 }, '#ffffff', factory);
    expect([...set.keys()]).toEqual([...LOGO_VARIANTS]);
    const sizes = Object.fromEntries(
      LOGO_VARIANTS.map((v, i) => [v, [surfaces[i]?.width, surfaces[i]?.height]]),
    ) as Record<LogoVariant, [number, number]>;
    expect(sizes).toEqual({
      logo: [1024, 256],
      'favicon-16': [16, 16],
      'favicon-32': [32, 32],
      'apple-touch-icon': [180, 180],
      'icon-192': [192, 192],
      'icon-512': [512, 512],
      'icon-maskable-512': [512, 512],
    });
    for (const s of surfaces) expect(s.draws).toHaveLength(1);
    expect(surfaces.filter((s) => s.fills.length > 0).map((s) => s.width)).toEqual([180, 512]);
    expect(await (set.get('favicon-16') as Blob).text()).toBe('16x16');
  });
});

describe('samplePixels and visiblePixels', () => {
  it('reads a small copy and skips transparent pixels', () => {
    const rgba = new Uint8ClampedArray([255, 0, 0, 255, 0, 255, 0, 0, 0, 0, 255, 200]);
    const { factory, surfaces } = recorder(rgba);
    expect(samplePixels({ width: 1024, height: 512 }, factory)).toEqual([0xffff0000, 0xff0000ff]);
    expect([surfaces[0]?.width, surfaces[0]?.height]).toEqual([128, 64]);
    expect(visiblePixels([1, 2, 3, 127])).toEqual([]);
  });
});

describe('iconBackground', () => {
  it('puts a dark logo on white and a light one on near-black', () => {
    expect(iconBackground(solid(0x1d4ed8))).toBe('#ffffff');
    expect(iconBackground(solid(0xfafafa))).toBe('#1a1a1a');
    expect(iconBackground([])).toBe('#ffffff');
  });
});

describe('proposePalette', () => {
  it.each([
    ['pure yellow', solid(0xffff00)],
    ['near-white', solid(0xfafafa)],
    ['pure white', solid(0xffffff)],
    ['black', solid(0x000000)],
    ['mid grey', solid(0x808080)],
    ['pure red', solid(0xff0000)],
    ['pure blue', solid(0x0000ff)],
    ['light cyan', solid(0x99ffff)],
    ['yellow and white', [...solid(0xffff00, 200), ...solid(0xffffff, 800)]],
    ['blue and orange', [...solid(0x1d4ed8, 600), ...solid(0xf97316, 300)]],
  ])('passes the contrast gate in both themes for %s', (_label, pixels) => {
    const palette = proposePalette(pixels);
    for (const theme of PALETTE_THEMES) {
      const report = checkTheme(theme, palette[theme]);
      expect(
        report.checks.filter((c) => !c.pass),
        `${theme} ${JSON.stringify(palette)}`,
      ).toEqual([]);
      expect(palette[theme].accent).toMatch(/^#[0-9a-f]{6}$/);
      expect(palette[theme].secondary).toMatch(/^#[0-9a-f]{6}$/);
    }
  });

  it('takes its accent from the logo: a blue logo gets a blue accent', () => {
    const palette = proposePalette(solid(0x1d4ed8));
    const blue = hexToOklch('#1d4ed8').h;
    for (const theme of PALETTE_THEMES) {
      expect(palette[theme].accent).not.toBe(DEFAULT_PALETTE[theme].accent);
      expect(Math.abs(hexToOklch(palette[theme].accent).h - blue)).toBeLessThan(20);
    }
  });

  it('keeps a yellow logo yellow: darker in the light theme, not the default green', () => {
    const palette = proposePalette(solid(0xffff00));
    const yellow = hexToOklch('#ffff00');
    const light = hexToOklch(palette.light.accent);
    expect(Math.abs(light.h - yellow.h)).toBeLessThan(20);
    expect(light.l).toBeLessThan(yellow.l);
    expect(Math.abs(hexToOklch(palette.dark.accent).h - yellow.h)).toBeLessThan(20);
  });

  it('gives a grey logo a grey accent', () => {
    const palette = proposePalette(solid(0x808080));
    expect(hexToOklch(palette.light.accent).c).toBeLessThan(0.01);
  });

  it('falls back to the default palette without visible pixels', () => {
    expect(proposePalette([])).toEqual(DEFAULT_PALETTE);
  });
});

describe('readLogoFile', () => {
  const bitmap = (width: number, height: number) =>
    ({ width, height, close: vi.fn() }) as unknown as ImageBitmap;

  it('decodes a PNG', async () => {
    const file = new Blob([new Uint8Array([...PNG_HEAD, 0, 0])], { type: 'image/png' });
    const decoded = bitmap(300, 80);
    await expect(readLogoFile(file, async () => decoded)).resolves.toBe(decoded);
  });

  it.each([
    ['a JPEG named .png', [0xff, 0xd8, 0xff, 0xe0, 0, 0x10, 0x4a, 0x46], 'notPng'],
    ['an SVG', [...new TextEncoder().encode('<svg xmlns="x"/>')], 'notPng'],
    ['an empty file', [], 'notPng'],
  ])('refuses %s', async (_label, bytes, code) => {
    const file = new Blob([new Uint8Array(bytes)], { type: 'image/png' });
    await expect(readLogoFile(file, async () => bitmap(1, 1))).rejects.toMatchObject({ code });
  });

  it('refuses a file above the input cap before reading it', async () => {
    const file = new Blob([new Uint8Array(LOGO_INPUT_MAX_BYTES + 1)]);
    const decode = vi.fn();
    await expect(readLogoFile(file, decode)).rejects.toMatchObject({ code: 'tooLarge' });
    expect(decode).not.toHaveBeenCalled();
  });

  it('refuses a PNG the browser cannot decode, or one with too many pixels', async () => {
    const file = new Blob([new Uint8Array(PNG_HEAD)]);
    await expect(
      readLogoFile(file, async () => {
        throw new DOMException('bad', 'InvalidStateError');
      }),
    ).rejects.toBeInstanceOf(LogoFileProblem);
    const huge = bitmap(9000, 10);
    await expect(readLogoFile(file, async () => huge)).rejects.toMatchObject({
      code: 'tooManyPixels',
    });
    expect(huge.close).toHaveBeenCalled();
  });

  it('checks the signature, not the name', () => {
    expect(hasPngSignature(new Uint8Array(PNG_HEAD))).toBe(true);
    expect(hasPngSignature(new Uint8Array(PNG_HEAD.slice(0, 7)))).toBe(false);
  });
});
