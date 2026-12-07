/**
 * IndexingPageComponent: Administration → Indexing (issue #225). Shows how far the indexing run
 * is and which folders the shared index covers (IndexStatusComponent). It has no start button:
 * the setup wizard starts a run. The component keeps checking while nothing runs, so a run
 * started later (`polder index`) shows up without a reload.
 */

import { Component } from '@angular/core';
import { TranslocoPipe } from '@jsverse/transloco';

import { IndexStatusComponent } from '../../components/index-status/index-status.component';

@Component({
  selector: 'pl-indexing',
  imports: [TranslocoPipe, IndexStatusComponent],
  template: `
    <div class="page">
      <h1>{{ 'admin.indexing.title' | transloco }}</h1>
      <p class="intro">{{ 'admin.indexing.intro' | transloco }}</p>
      <pl-index-status [watch]="true" />
    </div>
  `,
  styles: [
    `
      .page {
        max-width: 640px;
      }
      h1 {
        font-size: 1.2rem;
        margin: 0 0 8px;
      }
      .intro {
        margin: 0 0 16px;
        color: var(--pl-fg-muted);
        font-size: 0.88rem;
      }
    `,
  ],
})
export class IndexingPageComponent {}
