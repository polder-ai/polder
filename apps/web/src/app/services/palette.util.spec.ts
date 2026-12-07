/**
 * The palette math against the shared vectors (palette.vectors.json, also run by the gateway's
 * copy): WCAG contrast ratios, the derived neutrals (today's values for the default accent),
 * the gate's pass/fail matrix for the default palette and three fixture palettes, and the
 * nearest passing tone, which must always pass.
 */

import vectors from './palette.vectors.json';
import {
  BASE_NEUTRALS,
  DEFAULT_PALETTE,
  PALETTE_ROLES,
  PALETTE_THEMES,
  type PaletteColors,
  type PaletteRole,
  type PaletteTheme,
  type ThemeColors,
  checkTheme,
  contrastFieldErrors,
  contrastRatio,
  deriveNeutrals,
  formatRatio,
  hexToOklch,
  nearestPassingTone,
  oklchToHex,
} from './palette.util';

/** Accents around the hue circle, from grey to saturated, light to dark. */
function sweep(): string[] {
  const out: string[] = [];
  for (let h = 0; h < 360; h += 30) {
    for (const c of [0, 0.06, 0.2]) {
      for (const l of [0.25, 0.5, 0.75, 0.92]) out.push(oklchToHex({ l, c, h }));
    }
  }
  return out;
}

/** Both colors of `colors` replaced by their nearest passing tone, accent first. */
function fixed(theme: PaletteTheme, colors: ThemeColors): ThemeColors {
  let next = { ...colors };
  for (const role of PALETTE_ROLES) {
    const tone = nearestPassingTone(theme, next, role);
    expect(tone, `${theme} ${role} of ${JSON.stringify(colors)}`).not.toBeNull();
    next = { ...next, [role]: tone as string };
  }
  return next;
}

describe('contrastRatio', () => {
  it.each(vectors.contrast)('$fg on $bg is $ratio:1', ({ fg, bg, ratio }) => {
    expect(Math.abs(contrastRatio(fg, bg) - ratio)).toBeLessThan(0.01);
    expect(contrastRatio(bg, fg)).toBe(contrastRatio(fg, bg));
  });

  it('refuses anything but #rrggbb', () => {
    expect(() => contrastRatio('red', '#ffffff')).toThrow(/#rrggbb/);
  });

  it('formats a ratio rounded down, so a failing ratio never reads as passing', () => {
    expect(formatRatio(4.4999)).toBe('4.49');
    expect(formatRatio(21)).toBe('21.00');
    expect(formatRatio(contrastRatio('#777777', '#ffffff'))).toBe('4.47');
  });
});

describe('OKLCH', () => {
  it('round-trips every base neutral exactly', () => {
    for (const theme of PALETTE_THEMES) {
      for (const hex of Object.values(BASE_NEUTRALS[theme])) {
        expect(oklchToHex(hexToOklch(hex))).toBe(hex);
      }
    }
  });

  it('brings an out-of-gamut color into sRGB with the same lightness and hue', () => {
    const hex = oklchToHex({ l: 0.9, c: 0.4, h: 264 });
    expect(hex).toMatch(/^#[0-9a-f]{6}$/);
    const back = hexToOklch(hex);
    expect(Math.abs(back.l - 0.9)).toBeLessThan(0.01);
    expect(Math.abs(back.h - 264)).toBeLessThan(3);
  });
});

describe('deriveNeutrals', () => {
  it.each(vectors.neutrals)('$theme, accent $accent', ({ theme, accent, expected }) => {
    expect(deriveNeutrals(theme as PaletteTheme, accent)).toEqual(expected);
  });

  it('keeps today’s values for the default accent, in any letter case', () => {
    expect(deriveNeutrals('light', '#2A7354')).toEqual(BASE_NEUTRALS.light);
    expect(deriveNeutrals('dark', '#9AD3A9')).toEqual(BASE_NEUTRALS.dark);
  });

  it('gives plain greys for a grey accent', () => {
    for (const hex of Object.values(deriveNeutrals('dark', '#888888'))) {
      expect(hex.slice(1, 3)).toBe(hex.slice(3, 5));
      expect(hex.slice(3, 5)).toBe(hex.slice(5, 7));
    }
  });

  it('keeps body text, muted text and the status colors readable for any accent', () => {
    const status: Record<PaletteTheme, string[]> = {
      light: ['#b3261e', '#215f45'],
      dark: ['#f37168', '#9ad3a9'],
    };
    for (const theme of PALETTE_THEMES) {
      for (const accent of sweep()) {
        const n = deriveNeutrals(theme, accent);
        for (const fg of [n.fg, n.fgMuted, ...status[theme]]) {
          for (const bg of [n.bg, n.bgMuted, n.hover]) {
            expect(contrastRatio(fg, bg), `${theme} ${accent}: ${fg} on ${bg}`).toBeGreaterThan(
              4.5,
            );
          }
        }
      }
    }
  });
});

describe('the contrast gate', () => {
  it.each(vectors.palettes)('$name palette: the expected checks fail', ({ colors, failing }) => {
    for (const theme of PALETTE_THEMES) {
      const report = checkTheme(theme, colors[theme as PaletteTheme]);
      const failed = report.checks.filter((c) => !c.pass).map((c) => c.id);
      expect(failed, theme).toEqual(failing[theme as PaletteTheme]);
      expect(report.pass).toBe(failed.length === 0);
    }
  });

  it('passes the built-in palette, with white on the light accent and ink on the dark one', () => {
    expect(checkTheme('light', DEFAULT_PALETTE.light).onAccent).toBe('#ffffff');
    expect(checkTheme('dark', DEFAULT_PALETTE.dark).onAccent).toBe('#1e3d31');
    expect(contrastFieldErrors(DEFAULT_PALETTE)).toEqual({});
  });

  it('names each failing color as a settings key with the ratios, for the themes asked', () => {
    const saturated = vectors.palettes.find((p) => p.name === 'saturated')!.colors as PaletteColors;
    const errors = contrastFieldErrors(saturated);
    expect(Object.keys(errors).sort()).toEqual([
      'branding.colors.dark.accent',
      'branding.colors.light.accent',
      'branding.colors.light.secondary',
    ]);
    expect(errors['branding.colors.light.accent']).toMatch(
      /^fails the WCAG 2\.2 AA contrast in the light theme: 3\.\d\d:1 as text on the page background \(needs 4\.5:1\)/,
    );
    expect(Object.keys(contrastFieldErrors(saturated, ['dark']))).toEqual([
      'branding.colors.dark.accent',
    ]);
  });
});

describe('nearestPassingTone', () => {
  it('returns a passing color unchanged', () => {
    expect(nearestPassingTone('light', DEFAULT_PALETTE.light, 'accent')).toBe('#2a7354');
  });

  it.each(vectors.palettes)('fixes the $name palette in both themes', ({ colors }) => {
    for (const theme of PALETTE_THEMES) {
      const before = colors[theme as PaletteTheme];
      expect(checkTheme(theme, fixed(theme, before)).pass).toBe(true);
    }
  });

  it('returns the same tones as before', () => {
    const cases: [PaletteTheme, ThemeColors, PaletteRole, string][] = [
      ['light', { accent: '#a7c7e7', secondary: '#7a5810' }, 'accent', '#506d8a'],
      ['dark', { accent: '#9ad3a9', secondary: '#3b3b3b' }, 'secondary', '#818181'],
      ['light', { accent: '#1dcf64', secondary: '#7a5810' }, 'accent', '#007c37'],
      ['dark', { accent: '#777777', secondary: '#e3c26b' }, 'accent', '#8e8e8e'],
      ['light', { accent: '#ffffff', secondary: '#7a5810' }, 'accent', '#6a6a6a'],
      ['dark', { accent: '#000000', secondary: '#e3c26b' }, 'accent', '#8e8e8e'],
    ];
    for (const [theme, colors, role, tone] of cases) {
      expect(
        nearestPassingTone(theme, colors, role),
        `${theme} ${JSON.stringify(colors)} ${role}`,
      ).toBe(tone);
    }
  });

  it('always yields a passing palette, keeping the hue of a colorful input', () => {
    for (const theme of PALETTE_THEMES) {
      for (const accent of sweep()) {
        for (const secondary of ['#ffcc00', '#555555', accent]) {
          const after = fixed(theme, { accent, secondary });
          expect(checkTheme(theme, after).pass, `${theme} ${accent} ${secondary}`).toBe(true);
          const [a, b] = [hexToOklch(accent), hexToOklch(after.accent)];
          if (a.c > 0.05 && b.c > 0.05) {
            const turn = Math.abs(((a.h - b.h + 540) % 360) - 180);
            expect(turn, `${theme} ${accent} → ${after.accent}`).toBeLessThan(6);
          }
        }
      }
    }
    // 864 palettes, each fixed twice: well past the 5 s default on a slow CI runner.
  }, 60_000);
});
