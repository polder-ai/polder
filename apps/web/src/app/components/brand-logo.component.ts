/**
 * The product logo (mark plus wordmark), in the variant for the active
 * theme: the light logo on light surfaces, the dark one on dark. The files
 * come from the runtime branding (BrandingService, `branding.json`), so a
 * deployment can bring its own. An admin's uploaded logo (ADR 0012) wins and
 * serves both themes: any aspect ratio, kept within the same width and at
 * most 48 px high. The logo is never recoloured or placed on a plate.
 *
 * The default logo files carry the default product name as their wordmark.
 * With another name and no logo of its own, the square mark is shown with
 * the product name as text beside it (at most two lines).
 *
 * Variants:
 *   - `sidebar` (default): 152 px wide, top left in the sidebar;
 *   - `compact`: 112 px wide, for the header of the drawer layout.
 */

import { Component, computed, inject, input } from '@angular/core';

import { BrandingService, DEFAULT_BRANDING, logoAssetUrl } from '../services/branding.service';
import { ThemeService } from '../services/theme.service';

export type BrandLogoVariant = 'sidebar' | 'compact';

@Component({
  selector: 'pl-brand-logo',
  host: { '[class.compact]': "variant() === 'compact'" },
  template: `
    @if (textMark()) {
      <!-- Decorative: the name beside it is the accessible name. -->
      <img
        class="logo mark"
        data-testid="brand-logo"
        [src]="branding.branding().mark"
        alt=""
        width="64"
        height="64"
        decoding="async"
      />
      <span class="wordmark" data-testid="brand-wordmark">{{ branding.name() }}</span>
    } @else {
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
    }
  `,
  styles: [
    `
      :host {
        display: flex;
        align-items: center;
        gap: 10px;
      }
      :host(.compact) {
        gap: 8px;
      }
      .logo {
        display: block;
        width: 152px;
        height: auto;
      }
      :host(.compact) .logo {
        width: 112px;
        /* The header squeezes the logo instead of wrapping its controls. */
        min-width: 0;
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
        min-width: 0;
      }
      /* The mark at the size it has inside the full logo. */
      .logo.mark {
        flex: none;
        width: 40px;
        height: 40px;
      }
      :host(.compact) .logo.mark {
        width: 29px;
        height: 29px;
      }
      .wordmark {
        display: -webkit-box;
        -webkit-box-orient: vertical;
        -webkit-line-clamp: 2;
        overflow: hidden;
        overflow-wrap: anywhere;
        min-width: 0;
        font-weight: 600;
        line-height: 1.25;
        color: var(--pl-fg);
      }
      /* One line with an ellipsis: a long name must not make the header taller. */
      :host(.compact) .wordmark {
        display: block;
        max-width: 112px;
        font-size: 0.9rem;
        white-space: nowrap;
        text-overflow: ellipsis;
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

  /** A default logo file is in use, but the product has another name. */
  protected readonly textMark = computed(() => {
    const file = this.src();
    return (
      this.branding.branding().name !== DEFAULT_BRANDING.name &&
      (file === DEFAULT_BRANDING.logo.light || file === DEFAULT_BRANDING.logo.dark)
    );
  });
}
