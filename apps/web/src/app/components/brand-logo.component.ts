/**
 * The product logo (mark plus wordmark), in the variant for the active
 * theme: the light logo on light surfaces, the dark one on dark. The files
 * come from the runtime branding (BrandingService, `branding.json`), so a
 * deployment can bring its own. An admin's uploaded logo (ADR 0012) wins and
 * serves both themes: any aspect ratio, kept within the same width and at
 * most 48 px high. The logo is never recoloured or placed on a plate.
 *
 * Variants:
 *   - `sidebar` (default): 152 px wide, top left in the sidebar;
 *   - `compact`: 112 px wide, for the header of the drawer layout.
 */

import { Component, computed, inject, input } from '@angular/core';

import { BrandingService, logoAssetUrl } from '../services/branding.service';
import { ThemeService } from '../services/theme.service';

export type BrandLogoVariant = 'sidebar' | 'compact';

@Component({
  selector: 'pl-brand-logo',
  host: { '[class.compact]': "variant() === 'compact'" },
  template: `
    <img
      class="logo"
      data-testid="brand-logo"
      [class.uploaded]="uploaded()"
      [src]="src()"
      [alt]="branding.name()"
      [attr.width]="uploaded() ? null : 244"
      [attr.height]="uploaded() ? null : 64"
      decoding="async"
    />
  `,
  styles: [
    `
      :host {
        display: flex;
        align-items: center;
      }
      .logo {
        display: block;
        width: 152px;
        height: auto;
      }
      :host(.compact) .logo {
        width: 112px;
      }
      .logo.uploaded {
        width: auto;
        max-width: 152px;
        max-height: 48px;
      }
      :host(.compact) .logo.uploaded {
        width: auto;
        max-width: 112px;
        max-height: 36px;
      }
    `,
  ],
})
export class BrandLogoComponent {
  protected readonly branding = inject(BrandingService);
  private readonly theme = inject(ThemeService);

  readonly variant = input<BrandLogoVariant>('sidebar');

  protected readonly uploaded = computed(() => this.branding.branding().logoId !== null);

  protected readonly src = computed(() => {
    const { logo, logoId } = this.branding.branding();
    if (logoId !== null) return logoAssetUrl(logoId, 'logo');
    return this.theme.theme() === 'dark' ? logo.dark : logo.light;
  });
}
