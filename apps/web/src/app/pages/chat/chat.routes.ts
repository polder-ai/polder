/**
 * Lazy routes for the chat page (`/`). Mounted from app.routes.ts.
 *
 * The chat page renders answers with marked + highlight.js (see
 * app.highlight.ts and components/markdown.component.ts); loading it lazily
 * keeps all of that out of the initial bundle.
 *
 * Leaving the page while an incognito chat holds a question or a file asks
 * first (#252); yes ends the session, no stays.
 */

import { inject } from '@angular/core';
import type { CanDeactivateFn, Routes } from '@angular/router';

import { IncognitoService } from '../../services/incognito.service';
import { ChatPageComponent } from './chat.component';

/** Asks before an incognito chat with content is left for another page. */
export const incognitoCanDeactivate: CanDeactivateFn<ChatPageComponent> = () =>
  inject(IncognitoService).requestLeave();

export const CHAT_ROUTES: Routes = [
  {
    path: '',
    component: ChatPageComponent,
    canDeactivate: [incognitoCanDeactivate],
  },
];
