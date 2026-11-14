/**
 * The gateway's copy of the palette math (palette.ts): byte for byte the web app's
 * (apps/web/src/app/services/palette.util.ts), so both apply the same contrast gate, and right
 * against the shared vectors (apps/web/src/app/services/palette.vectors.json).
 */

import { readFileSync } from 'node:fs';
import { join } from 'node:path';

import { DEFAULT_BRANDING } from './branding';
import {
  checkTheme,
  contrastFieldErrors,
  contrastRatio,
  DEFAULT_PALETTE,
  deriveNeutrals,
  nearestPassingTone,
  PALETTE_ROLES,
  PALETTE_THEMES,
  type PaletteColors,
  type PaletteTheme,
  type ThemeColors,
} from './palette';

const WEB_SERVICES = join(__dirname, '..', '..', '..', 'web', 'src', 'app', 'services');

interface Vectors {
  contrast: { fg: string; bg: string; ratio: number }[];
  neutrals: { theme: PaletteTheme; accent: string; expected: Record<string, string> }[];
  palettes: {
    name: string;
    colors: PaletteColors;
    failing: Record<PaletteTheme, string[]>;
  }[];
}

const vectors = JSON.parse(
  readFileSync(join(WEB_SERVICES, 'palette.vectors.json'), 'utf8'),
) as Vectors;

describe('palette (the gateway’s copy)', () => {
  it('is the web app’s palette.util.ts, byte for byte', () => {
    expect(readFileSync(join(__dirname, 'palette.ts'), 'utf8')).toBe(
      readFileSync(join(WEB_SERVICES, 'palette.util.ts'), 'utf8'),
    );
  });

  it('has the default palette of the branding defaults', () => {
    expect(DEFAULT_BRANDING.colors).toEqual(DEFAULT_PALETTE);
  });

  it.each(vectors.contrast)('$fg on $bg is $ratio:1', ({ fg, bg, ratio }) => {
    expect(Math.abs(contrastRatio(fg, bg) - ratio)).toBeLessThan(0.01);
  });

  it.each(vectors.neutrals)('derives the neutrals of $theme for $accent', (v) => {
    expect(deriveNeutrals(v.theme, v.accent)).toEqual(v.expected);
  });

  it.each(vectors.palettes)('$name palette: the expected checks fail', ({ colors, failing }) => {
    for (const theme of PALETTE_THEMES) {
      const failed = checkTheme(theme, colors[theme])
        .checks.filter((c) => !c.pass)
        .map((c) => c.id);
      expect(failed).toEqual(failing[theme]);
    }
  });

  it.each(vectors.palettes)('the nearest passing tones fix the $name palette', ({ colors }) => {
    const fixed: PaletteColors = structuredClone(colors);
    for (const theme of PALETTE_THEMES) {
      let next: ThemeColors = fixed[theme];
      for (const role of PALETTE_ROLES) {
        next = { ...next, [role]: nearestPassingTone(theme, next, role) ?? next[role] };
      }
      fixed[theme] = next;
    }
    expect(contrastFieldErrors(fixed)).toEqual({});
  });
});
