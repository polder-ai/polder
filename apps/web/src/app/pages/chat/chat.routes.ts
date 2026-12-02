/**
 * Lazy routes for the chat page (`/`). Mounted from app.routes.ts.
 *
 * The chat page renders answers with marked + highlight.js (see
 * app.highlight.ts and components/markdown.component.ts); loading it lazily
 * keeps all of that out of the initial bundle.
 */

import type { Routes } from '@angular/router';

import { ChatPageComponent } from './chat.component';

export const CHAT_ROUTES: Routes = [
  {
    path: '',
    component: ChatPageComponent,
  },
];
