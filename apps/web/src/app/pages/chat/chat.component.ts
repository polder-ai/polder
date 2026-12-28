/**
 * Single-page chat route at `/`.
 *
 * Wires the message list, chat input, citation panel, thread sidebar and
 * the header (logo, admin entry, language switch, theme toggle, sign-in
 * status) to the `ChatService` signal store.
 *
 * Layout: sidebar | page. On wide screens (from 1100 px) the citation panel
 * opens in a column of its own beside the conversation, under the header;
 * narrower, it is a modal overlay and, up to 800 px, the sidebar a drawer.
 *
 * Roles and permissions, only when the capabilities carry an `access`
 * (CURRENT_ACCESS):
 *   - no `documents`, or no local chat to use it from (the server then
 *     lists documents as unavailable, `no_chat`): no attach button,
 *     drop-zone or tool picker, so the tool list is never fetched;
 *   - no local chat: the composer is disabled with the reason;
 *   - a policy 403 on a question, or a refused pick (#480): the inline notice
 *     above the composer, and the question back in the composer with its picks
 *     (ChatService.composerRestore);
 *   - no access at all: the blocking overlay.
 *
 * Files of a chat (#413, ADR 0024), while projects are available and the role
 * grants `documents`, never in incognito: "Add to this chat (only you)" in the
 * composer menu, and a dropped file, keep the file with this chat
 * (ChatConversationFiles); its chips show above the composer, also when the
 * chat comes back on screen. A question asked while such a file is still on
 * its way shows at once with "Reading the file…" and is sent when the file is
 * ready (ChatService.submit with a gate). "Analyze a PDF (not saved)" opens
 * the tool picker as soon as the PDF is chosen, so a typed question is never
 * dropped: Enter always asks it.
 *
 * An administrator whose documents folder can take files
 * (`capabilities.uploads.autoTarget`, ADR 0020) gets "Add to shared documents"
 * in the composer menu (ChatSharedUploads): the first time, a confirmation that
 * names the folder (read from the admin-only index status) and says everyone
 * can see the file; then its chips next to the project ones.
 *
 * Incognito chat (#252, ADR 0020), only while `capabilities.incognito.available`:
 * a labeled toggle in the header on wide screens ("New incognito chat" in the
 * drawer on narrow ones) always starts a new conversation (IncognitoService).
 * While it is on: a strip under the header with Leave, a dashed composer, the
 * placeholder "Ask privately…", the page title "Incognito · <product>", files go
 * to the session only (no PDF analysis, shared documents or calculation), and
 * the project choice is replaced by the reason it is off. Leaving with a
 * question or file asks first: the toggle, Leave, a thread or "New chat" in the
 * sidebar, and navigating to another page (incognitoCanDeactivate).
 *
 * A new, empty chat shows the start screen (StartScreenComponent): a greeting
 * and example questions. A picked question goes into the composer, not out. The
 * cow (CowComponent) stands on the composer meanwhile and walks off when the
 * first question is sent. She is there unless the administrator
 * (`branding.mascot`) or this user (MascotService) turned her off, or the window
 * is too low for her and the questions together (LOW_VIEWPORT_QUERY).
 */

import {
  Component,
  DOCUMENT,
  DestroyRef,
  ElementRef,
  OnDestroy,
  type Signal,
  type Type,
  afterRenderEffect,
  computed,
  effect,
  inject,
  linkedSignal,
  signal,
  untracked,
  viewChild,
} from '@angular/core';
import { NgComponentOutlet } from '@angular/common';
import { Title } from '@angular/platform-browser';
import { TranslocoPipe, TranslocoService } from '@jsverse/transloco';
import type { DocumentTool, Snippet, SourcePick } from '@polder-ai/shared-types';

import { AccessBlockedOverlayComponent } from '../../components/access-blocked-overlay.component';
import { AdminEntryButtonComponent } from '../../components/admin-entry-button.component';
import { AuthStatusComponent } from '../../components/auth-status.component';
import { BrandLogoComponent } from '../../components/brand-logo.component';
import { ChatInputComponent, type PickedQuestion } from '../../components/chat-input.component';
import { CitationPanelComponent } from '../../components/citation-panel.component';
import { ConfirmDialogComponent } from '../../components/confirm-dialog.component';
import type { CowComponent, CowPresence } from '../../components/cow/cow.component';
import {
  currentFocus,
  focusableWithin,
  restoreFocus,
  trapTabKey,
} from '../../components/dialog-focus.util';
import { DocumentToolPickerComponent } from '../../components/document-tool-picker/document-tool-picker.component';
import { ErrorBannerComponent } from '../../components/error-banner.component';
import { FileAttachPillComponent } from '../../components/file-attach-pill/file-attach-pill.component';
import {
  ImageLightboxComponent,
  type SnippetImageRef,
} from '../../components/image-lightbox.component';
import { LoginRequiredOverlayComponent } from '../../components/login-required-overlay.component';
import { LanguageSwitchComponent } from '../../components/language-switch.component';
import { MessageListComponent } from '../../components/message-list.component';
import type { CitationRef } from '../../components/message.component';
import { ProjectPickerComponent } from '../../components/project-picker/project-picker.component';
import { ProjectUploadChipsComponent } from '../../components/project-upload-chips/project-upload-chips.component';
import { ProjectsEntryButtonComponent } from '../../components/projects-entry-button.component';
import {
  type MascotState,
  StartScreenComponent,
  type StartScope,
} from '../../components/start-screen/start-screen.component';
import { ThemeToggleComponent } from '../../components/theme-toggle.component';
import { ThinkingIndicatorComponent } from '../../components/thinking-indicator.component';
import { ThreadSidebarComponent } from '../../components/thread-sidebar/thread-sidebar.component';
import { errorText } from '../../i18n/error-texts';
import { type I18nText, i18nText } from '../../i18n/i18n-text';
import { I18nTextPipe } from '../../i18n/i18n-text.pipe';
import { LanguageService } from '../../i18n/language.service';
import type { ChatMessage } from '../../models/chat-message.model';
import {
  AccessDeniedError,
  CURRENT_ACCESS,
  accessDeniedText,
  documentsOffered,
} from '../../services/access.util';
import { BrandingService } from '../../services/branding.service';
import { ChatConversationFiles } from '../../services/chat-conversation-files.service';
import { ChatProjectUploads } from '../../services/chat-project-uploads.service';
import { ChatSharedUploads, type SharedFolder } from '../../services/chat-shared-uploads.service';
import { ChatService, type ComposerText, nextComposerTick } from '../../services/chat.service';
import { ConnectivityService } from '../../services/connectivity.service';
import { DocumentToolsError, DocumentToolsService } from '../../services/document-tools.service';
import { IncognitoService } from '../../services/incognito.service';
import { MascotService } from '../../services/mascot.service';
import { ThreadsService } from '../../services/threads.service';

/**
 * Defense-in-depth file-size cap. The real cap lives in
 * `documentTools.maxFileSizeMb` on the API gateway + sidecar; this constant
 * lets the FE bail out before even sending a 25 MB+ file across TLS.
 *
 * TODO: ideally this comes from a runtime config endpoint (e.g. /healthz or
 * /api/documents/tools metadata) so the three layers stay in lockstep.
 * Hardcoded for v1 to keep the wire-contract minimal.
 */
const MAX_PDF_BYTES = 25 * 1024 * 1024;
const ALLOWED_PDF_MIME = 'application/pdf';
/** Translation keys of the progress words shown while a document tool runs. */
const DOC_TOOL_WORD_KEYS: readonly string[] = [
  'chat.documents.progress.reading',
  'chat.documents.progress.analyzingTables',
  'chat.documents.progress.detectingCountries',
];

/** The drawer layout's breakpoint — keep in sync with the `@media` rules below. */
const DRAWER_LAYOUT_QUERY = '(max-width: 800px)';

/**
 * Below this width the citation panel is a modal overlay; from 1100 px on it
 * gets a column of its own: the 280 px sidebar, the 420 px panel and an
 * answer column of at least 400 px (a phone-width read) fit side by side.
 */
const PANEL_OVERLAY_QUERY = '(max-width: 1099px)';

/**
 * Too low for the cow: the room she needs goes to the greeting and the questions. A phone needs
 * more height, as the questions wrap there.
 */
const LOW_VIEWPORT_QUERY = '(max-height: 599px), (max-width: 480px) and (max-height: 699px)';

/**
 * Live `matches` state of a CSS media query, as a signal. Follows the query's
 * own `change` event, which fires only when the breakpoint is crossed (unlike
 * `resize`), and stops listening when the calling context is destroyed.
 * Without `matchMedia` (server rendering, jsdom) it stays `false`. Must run
 * in an injection context.
 */
function mediaQuerySignal(query: string): Signal<boolean> {
  const view = inject(DOCUMENT).defaultView;
  if (!view || typeof view.matchMedia !== 'function') {
    return signal(false).asReadonly();
  }
  const list = view.matchMedia(query);
  const matches = signal(list.matches);
  const onChange = (): void => matches.set(list.matches);
  list.addEventListener('change', onChange);
  inject(DestroyRef).onDestroy(() => list.removeEventListener('change', onChange));
  return matches.asReadonly();
}

@Component({
  selector: 'pl-chat-page',
  host: { '(document:keydown)': 'onDocumentKeydown($event)' },
  providers: [ChatProjectUploads, ChatSharedUploads, ChatConversationFiles],
  imports: [
    AccessBlockedOverlayComponent,
    ConfirmDialogComponent,
    AdminEntryButtonComponent,
    AuthStatusComponent,
    BrandLogoComponent,
    LoginRequiredOverlayComponent,
    MessageListComponent,
    StartScreenComponent,
    NgComponentOutlet,
    ChatInputComponent,
    ProjectPickerComponent,
    ProjectUploadChipsComponent,
    ProjectsEntryButtonComponent,
    CitationPanelComponent,
    ErrorBannerComponent,
    LanguageSwitchComponent,
    ThemeToggleComponent,
    ThreadSidebarComponent,
    FileAttachPillComponent,
    DocumentToolPickerComponent,
    ThinkingIndicatorComponent,
    ImageLightboxComponent,
    TranslocoPipe,
    I18nTextPipe,
  ],
  template: `
    <pl-login-required-overlay />
    <pl-access-blocked-overlay />
    <a class="skip-link" href="#pl-main">{{ 'shell.skipToConversation' | transloco }}</a>
    <pl-error-banner />
    <div
      class="layout"
      [class.layout-sidebar-open]="effectiveSidebarOpen()"
      [class.layout-sidebar-closed]="!effectiveSidebarOpen()"
    >
      <!-- The backdrop only renders in the drawer (mobile) layout. -->
      @if (sidebarOpen()) {
        <button
          type="button"
          class="sidebar-backdrop"
          data-testid="sidebar-backdrop"
          [attr.aria-label]="'shell.header.closeSidebar' | transloco"
          animate.enter="sidebar-backdrop-enter"
          animate.leave="sidebar-backdrop-leave"
          (click)="closeSidebar()"
        ></button>
      }
      <pl-thread-sidebar
        class="sidebar"
        [class.sidebar-open]="sidebarOpen()"
        (click)="onSidebarClick($event)"
      />

      <main id="pl-main" class="main" tabindex="-1" [class.main-panel-column]="!panelOverlay()">
        <header class="header">
          <button
            type="button"
            class="hamburger-btn"
            data-testid="hamburger-btn"
            [attr.aria-label]="'shell.header.openSidebar' | transloco"
            [attr.aria-expanded]="sidebarOpen()"
            (click)="toggleSidebar()"
          >
            <svg
              xmlns="http://www.w3.org/2000/svg"
              viewBox="0 0 24 24"
              width="20"
              height="20"
              fill="none"
              stroke="currentColor"
              stroke-width="2"
              stroke-linecap="round"
              stroke-linejoin="round"
              aria-hidden="true"
            >
              <line x1="3" y1="6" x2="21" y2="6" />
              <line x1="3" y1="12" x2="21" y2="12" />
              <line x1="3" y1="18" x2="21" y2="18" />
            </svg>
          </button>
          <!-- On the drawer layout the sidebar logo is off-screen. The logo is
               decorative: the page heading below is the one place that names the
               product, in both layouts (hidden from view, not from assistive
               technology, where the logo takes its place). -->
          <pl-brand-logo class="header-logo" variant="compact" aria-hidden="true" />
          <h1 class="header-title" data-testid="page-heading">{{ branding.name() }}</h1>
          <div class="header-actions">
            @if (incognito.offered() || incognito.active()) {
              <button
                type="button"
                class="incognito-toggle"
                data-testid="incognito-toggle"
                [attr.aria-pressed]="incognito.active()"
                [disabled]="incognito.starting()"
                (click)="onIncognitoToggle()"
              >
                {{ 'shell.incognito.toggle' | transloco }}
              </button>
            }
            <pl-projects-entry-button />
            <pl-admin-entry-button />
            <pl-language-switch />
            <pl-theme-toggle />
            <pl-auth-status />
          </div>
        </header>

        @if (incognito.active()) {
          <div class="incognito-strip" role="status" data-testid="incognito-strip">
            <span class="incognito-strip-text">{{ 'shell.incognito.strip' | transloco }}</span>
            <button
              type="button"
              class="pl-btn pl-btn--sm"
              data-testid="incognito-leave"
              (click)="onIncognitoLeave()"
            >
              {{ 'shell.incognito.leave' | transloco }}
            </button>
          </div>
        }
        @if (incognito.notice(); as notice) {
          <div class="incognito-strip" role="alert" data-testid="incognito-notice">
            <span class="incognito-strip-text">{{ notice | plText }}</span>
            <button
              type="button"
              class="doc-tool-error-dismiss"
              [attr.aria-label]="'common.actions.dismiss' | transloco"
              (click)="incognito.dismissNotice()"
            >
              ✕
            </button>
          </div>
        }

        <pl-message-list
          class="message-list"
          [messages]="chat.messages()"
          [loading]="chat.loading()"
          [streaming]="chat.streaming()"
          [phase]="chat.phase()"
          [waiting]="chat.waitingForFiles()"
          [errorState]="chat.errorState()"
          [feedback]="feedbackOffered()"
          (citationClick)="onCitationClick($event)"
          (retry)="chat.retryLast()"
          (imageClick)="onImageClick($event)"
        >
          @if (chatEmpty()) {
            <pl-start-screen
              [scope]="startScope()"
              [canAddFile]="canAddFile()"
              [mascot]="mascotState()"
              (questionPick)="onPromptPick($event)"
              (mascotToggle)="mascot.toggle()"
            />
          }
        </pl-message-list>

        <footer #composerArea class="composer-wrap">
          @if (chat.accessNotice(); as notice) {
            <div class="doc-tool-error" role="alert" data-testid="access-notice">
              <span class="doc-tool-error-text">{{ notice.text | plText }}</span>
              <button
                type="button"
                class="doc-tool-error-dismiss"
                [attr.aria-label]="'common.actions.dismiss' | transloco"
                (click)="chat.dismissAccessNotice()"
              >
                ✕
              </button>
            </div>
          }
          @if (threads.deleteNotice(); as deleteNotice) {
            <div class="doc-tool-error" role="alert" data-testid="thread-delete-notice">
              <span class="doc-tool-error-text">{{ deleteNotice | plText }}</span>
              <button
                type="button"
                class="doc-tool-error-dismiss"
                [attr.aria-label]="'common.actions.dismiss' | transloco"
                (click)="threads.dismissDeleteNotice()"
              >
                ✕
              </button>
            </div>
          }
          @if (docToolError(); as docError) {
            <div class="doc-tool-error" role="alert" data-testid="doc-tool-error">
              <span class="doc-tool-error-text">{{ docError | plText }}</span>
              <button
                type="button"
                class="doc-tool-error-dismiss"
                [attr.aria-label]="'chat.documents.dismissError' | transloco"
                (click)="clearDocToolError()"
              >
                ✕
              </button>
            </div>
          }
          @if (docToolRunning()) {
            <pl-thinking-indicator [active]="true" [words]="docToolWords()" />
          }
          @if (attachedFile() && documentsAllowed() && !incognito.active()) {
            <pl-file-attach-pill [file]="attachedFile()" (remove)="clearAttachedFile()" />
          }
          <pl-project-upload-chips
            data-testid="chat-file-chips"
            [uploads]="chatFiles.uploads()"
            [refreshFailed]="chatFiles.refreshFailed()"
            [chatFiles]="true"
            (retry)="chatFiles.retry($event)"
            (remove)="onRemoveChatFile($event)"
            (resolve)="chatFiles.resolveConflict($event.key, $event.choice)"
          />
          <!-- The polite live region of the chat's own files (#413). -->
          <p
            class="visually-hidden"
            role="status"
            aria-live="polite"
            data-testid="chat-file-announcer"
          >
            {{ chatFiles.announcement() }}
          </p>
          <pl-project-upload-chips
            data-testid="incognito-upload-chips"
            [uploads]="incognito.uploads()"
            (remove)="onRemoveIncognitoUpload($event)"
          />
          <pl-project-upload-chips
            [uploads]="projectUploads.uploads()"
            [refreshFailed]="projectUploads.refreshFailed()"
            (retry)="projectUploads.retry($event)"
            (remove)="onRemoveProjectUpload($event)"
            (resolve)="projectUploads.resolveConflict($event.key, $event.choice)"
          />
          <!-- The one polite live region of the project uploads: started, ready. -->
          <p
            class="visually-hidden"
            role="status"
            aria-live="polite"
            data-testid="project-upload-announcer"
          >
            {{ projectUploads.announcement() }}
          </p>
          <pl-project-upload-chips
            data-testid="shared-upload-chips"
            [uploads]="sharedUploads.uploads()"
            [refreshFailed]="sharedUploads.refreshFailed()"
            (retry)="sharedUploads.retry($event)"
            (remove)="onRemoveSharedUpload($event)"
          />
          <!-- The polite live region of the shared-folder uploads (ADR 0020). -->
          <p
            class="visually-hidden"
            role="status"
            aria-live="polite"
            data-testid="shared-upload-announcer"
          >
            {{ sharedUploads.announcement() }}
          </p>
          @if (chat.askBlocked(); as reason) {
            <p class="composer-note" role="note" data-testid="ask-blocked">{{ reason | plText }}</p>
          }
          <!-- Incognito: the only upload target is the session (the project item adds to it). -->
          <pl-chat-input
            [preset]="presetQuestion()"
            [disabled]="docToolRunning() || chat.askBlocked() !== null || incognito.starting()"
            [streaming]="chat.streaming()"
            [destination]="chat.surface() + ' ' + (chat.projectId() ?? '')"
            [incognito]="incognito.active()"
            [attachEnabled]="documentsAllowed() && !incognito.active()"
            [chatFilesEnabled]="chatFilesOffered()"
            [projectUpload]="incognito.active() || projectUploads.offered()"
            [projectName]="projectUploads.target()?.name ?? null"
            [inboxUpload]="projectUploads.inboxDefault()"
            [projectIsInbox]="projectUploads.targetIsInbox()"
            [projectPending]="projectUploads.projectPending()"
            [projectAccept]="projectUploads.accept()"
            [sharedUpload]="sharedUploads.offered() && !incognito.active()"
            [sharedConfirmed]="sharedUploads.confirmed()"
            [sharedAccept]="sharedUploads.accept()"
            [calculateEnabled]="calculateOffered() && !incognito.active()"
            (input)="onComposerInput($event)"
            (submitQuestion)="onSubmitQuestion($event)"
            (submitCalculation)="onSubmitCalculation($event)"
            (submitPicked)="onSubmitPicked($event)"
            (stopAnswer)="chat.cancel()"
            (attach)="onAttachFile($event)"
            (attachToChat)="chatFiles.add($event)"
            (attachToProject)="onAttachToProject($event)"
            (attachToShared)="sharedUploads.add($event)"
            (sharedUploadConfirm)="onSharedUploadConfirm()"
          />
          <pl-confirm-dialog
            data-testid="shared-upload-confirm"
            [open]="sharedConfirmOpen()"
            [title]="'chat.sharedUpload.confirm.title' | transloco"
            [message]="
              sharedFolder()
                ? ('chat.sharedUpload.confirm.message'
                  | transloco: { folder: sharedFolder()?.path ?? '' })
                : ('chat.sharedUpload.confirm.messageNoFolder' | transloco)
            "
            [confirmLabel]="'chat.sharedUpload.confirm.ok' | transloco"
            (confirm)="onSharedUploadConfirmed()"
            (cancel)="sharedConfirmOpen.set(false)"
          />
          @if (incognito.active()) {
            <p class="composer-note" role="note" data-testid="incognito-projects-off">
              {{ 'shell.incognito.projectsOff' | transloco }}
            </p>
          } @else {
            <pl-project-picker />
          }
          <pl-confirm-dialog
            data-testid="incognito-leave-confirm"
            [open]="incognito.confirmOpen()"
            [title]="'shell.incognito.confirmTitle' | transloco"
            [message]="'shell.incognito.confirmMessage' | transloco"
            [confirmLabel]="'shell.incognito.confirmOk' | transloco"
            [danger]="true"
            (confirm)="incognito.answerLeave(true)"
            (cancel)="incognito.answerLeave(false)"
          />
          @if (documentsAllowed() && !incognito.active()) {
            <pl-document-tool-picker
              [open]="pickerOpen()"
              [tools]="availableTools()"
              [file]="attachedFile()"
              (pick)="onToolPick($event)"
              (cancel)="closePicker()"
            />
          }
        </footer>

        @if (mascotState() === 'shown') {
          <ng-container
            [ngComponentOutlet]="cowType()"
            [ngComponentOutletInputs]="{ presence: cowPresence(), ground: composerArea }"
          />
        }

        <!-- Last in the page's tab order, after the composer. Wide screens:
             a column beside the conversation (.main-panel-column); else a
             modal overlay. -->
        <pl-citation-panel
          [(snippet)]="activeSnippet"
          [modal]="panelOverlay()"
          (openImage)="onImageClick($event)"
        />
      </main>

      <pl-image-lightbox [(ref)]="activeImage" />
    </div>
  `,
  styles: [
    `
      /* The offline banner and the app share exactly one viewport height, so
         the banner never pushes the layout below the fold. 100dvh follows
         the visible viewport as mobile browser toolbars show and hide. */
      :host {
        display: flex;
        flex-direction: column;
        height: 100dvh;
      }
      /* Styled as a button, so no link underline. */
      .skip-link {
        position: absolute;
        left: 8px;
        top: 8px;
        padding: 8px 12px;
        background: var(--pl-bg-muted);
        color: var(--pl-fg);
        border: 1px solid var(--pl-border);
        border-radius: 6px;
        text-decoration: none;
        z-index: 100;
        transform: translateY(-200%);
        transition: transform 120ms ease;
      }
      /* It slides in over the logo (on its white plate in dark), so a halo
         in its own fill keeps the focus ring on a known surface. */
      .skip-link:focus {
        transform: translateY(0);
        box-shadow: 0 0 0 6px var(--pl-bg-muted);
      }
      /* The skip link's target: focus only moves the reading position here,
         so no ring around the whole chat. */
      main:focus {
        outline: none;
      }
      /* minmax(0, 1fr): the row is exactly as tall as the layout, so tall
         content scrolls inside the message list instead of growing the
         page (an auto row would size itself to the content). */
      .layout {
        display: grid;
        grid-template-columns: 280px 1fr;
        grid-template-rows: minmax(0, 1fr);
        flex: 1;
        min-height: 0;
        background: var(--pl-bg);
        color: var(--pl-fg);
        position: relative;
      }
      .sidebar {
        display: flex;
        flex-direction: column;
        min-height: 0;
        height: 100%;
      }
      /* Desktop manual override: when the user explicitly closes
         the sidebar above 800 px, hide it without restructuring the grid. */
      .layout-sidebar-closed > .sidebar {
        display: none;
      }
      .layout-sidebar-closed {
        grid-template-columns: 1fr;
      }
      /* Hamburger only shown on small viewports (see media query below). */
      .hamburger-btn {
        display: none;
        background: transparent;
        border: 1px solid transparent;
        color: var(--pl-fg-muted);
        cursor: pointer;
        padding: 8px;
        border-radius: 6px;
        min-width: 44px;
        min-height: 44px;
        align-items: center;
        justify-content: center;
      }
      .hamburger-btn:hover {
        background: var(--pl-hover);
        color: var(--pl-fg);
      }
      /* The logo's plate (white in dark) starts 4px to its right: the focus
         ring hugs the button so the header shows between the two. */
      .hamburger-btn:focus-visible {
        outline-offset: 0;
      }
      /* Header logo only shown on small viewports, next to the hamburger. */
      .header-logo {
        display: none;
      }
      .sidebar-backdrop {
        display: none;
        position: fixed;
        inset: 0;
        background: rgba(0, 0, 0, 0.35);
        border: 0;
        padding: 0;
        cursor: pointer;
        /* Above the sticky offline banner (50), so the open drawer dims the
           whole screen. */
        z-index: 60;
      }
      /* Shift+Tab reaches it while the drawer is open: the ring runs just
         inside the screen edge, where the default offset is off screen. */
      .sidebar-backdrop:focus-visible {
        outline-offset: -4px;
      }
      /* animate.enter / animate.leave classes: the dimming fades in and out
         in step with the drawer's 200 ms slide. The leave keeps its end
         state until Angular removes the element, and ignores clicks
         meanwhile. */
      .sidebar-backdrop-enter {
        animation: pl-backdrop-fade 200ms ease-out;
      }
      .sidebar-backdrop-leave {
        animation: pl-backdrop-fade 200ms ease-out reverse forwards;
        pointer-events: none;
      }
      @keyframes pl-backdrop-fade {
        from {
          opacity: 0;
        }
        to {
          opacity: 1;
        }
      }
      @media (prefers-reduced-motion: reduce) {
        .sidebar-backdrop-enter,
        .sidebar-backdrop-leave {
          animation: none;
        }
      }
      .main {
        /* The area the cow covers (CowComponent). */
        position: relative;
        display: flex;
        flex-direction: column;
        min-width: 0;
        height: 100%;
      }
      /* Wide screens: the citation panel takes a column of its own beside
         the conversation instead of covering the answer, which narrows. The
         header keeps the full width above both, so its controls wrap no
         further. An auto track: as wide as the panel while it is on screen
         (its slide-out included), no width at all otherwise. */
      .main-panel-column {
        display: grid;
        grid-template-columns: minmax(0, 1fr) auto;
        grid-template-rows: auto auto minmax(0, 1fr) auto;
        grid-template-areas:
          'header header'
          'strip strip'
          'list panel'
          'composer panel';
      }
      .main-panel-column > .header {
        grid-area: header;
      }
      .main-panel-column > .incognito-strip {
        grid-area: strip;
      }
      .main-panel-column > .message-list {
        grid-area: list;
      }
      .main-panel-column > .composer-wrap {
        grid-area: composer;
      }
      .main-panel-column > pl-citation-panel {
        grid-area: panel;
      }
      .header {
        display: flex;
        align-items: center;
        justify-content: space-between;
        padding: 14px 24px;
        border-bottom: 1px solid var(--pl-border);
        gap: 12px;
      }
      /* A labeled ghost button; pressed while the incognito chat is on (#252). */
      .incognito-toggle {
        background: transparent;
        border: 1px dashed var(--pl-border);
        color: var(--pl-fg);
        padding: 6px 12px;
        border-radius: 999px;
        cursor: pointer;
        font-size: 0.88rem;
      }
      .incognito-toggle:hover {
        background: var(--pl-hover);
      }
      .incognito-toggle[aria-pressed='true'] {
        background: var(--pl-bg-muted);
        border-color: var(--pl-fg-muted);
      }
      .incognito-strip {
        display: flex;
        align-items: center;
        gap: 12px;
        padding: 8px 24px;
        background: var(--pl-bg-muted);
        border-bottom: 1px dashed var(--pl-border);
        font-size: 0.88rem;
        color: var(--pl-fg);
      }
      .incognito-strip-text {
        flex: 1;
      }
      .header-title {
        min-width: 0;
        margin: 0;
        font-size: inherit;
        line-height: inherit;
        overflow-wrap: anywhere;
        font-weight: 500;
        color: var(--pl-fg-muted);
      }
      .header-actions {
        display: flex;
        gap: 10px;
        align-items: center;
        flex-wrap: wrap;
        justify-content: flex-end;
      }
      .message-list {
        flex: 1;
        display: flex;
        min-height: 0;
        max-width: 820px;
        width: 100%;
        margin: 0 auto;
      }
      .composer-wrap {
        max-width: 820px;
        width: 100%;
        margin: 0 auto;
        padding: 12px 8px 24px;
        display: flex;
        flex-direction: column;
        gap: 8px;
        align-items: center;
      }
      .composer-wrap > pl-chat-input {
        align-self: stretch;
      }
      .doc-tool-error {
        display: flex;
        align-items: center;
        gap: 10px;
        padding: 8px 12px;
        background: var(--pl-bg-muted);
        border: 1px solid var(--pl-accent-special-border);
        border-radius: 8px;
        font-size: 0.85rem;
        color: var(--pl-fg);
        align-self: stretch;
      }
      .doc-tool-error-text {
        flex: 1;
      }
      .doc-tool-error-dismiss {
        background: transparent;
        border: 0;
        color: var(--pl-fg-muted);
        cursor: pointer;
        font-size: 0.95rem;
        padding: 2px 6px;
        border-radius: 999px;
      }
      .doc-tool-error-dismiss:hover,
      .doc-tool-error-dismiss:focus-visible {
        background: var(--pl-hover);
        color: var(--pl-fg);
      }
      .visually-hidden {
        position: absolute;
        width: 1px;
        height: 1px;
        padding: 0;
        margin: -1px;
        overflow: hidden;
        clip: rect(0, 0, 0, 0);
        white-space: nowrap;
        border: 0;
      }
      /* A standing explanation (nothing to ask for this role): muted, but
         readable at full size. */
      .composer-note {
        margin: 0;
        align-self: stretch;
        font-size: 0.85rem;
        line-height: 1.45;
        color: var(--pl-fg-muted);
        text-align: center;
      }

      /* Drawer-toggle pattern below 800 px. */
      @media (max-width: 800px) {
        .layout {
          grid-template-columns: 1fr;
        }
        .hamburger-btn {
          display: inline-flex;
        }
        /* Compact header: menu, logo (in place of the title) and
           the icon-only admin/language/theme/auth controls in one row. */
        .header {
          flex-wrap: nowrap;
          justify-content: flex-start;
          gap: 0;
          padding: 8px;
        }
        .hamburger-btn {
          flex: none;
        }
        /* The logo gives way to the controls (a long name is cut with an
           ellipsis) so the row does not wrap down to 360 px and the header keeps
           its height. */
        .header-logo {
          display: flex;
          flex: 0 1 auto;
          min-width: 76px;
          margin: 0 auto 0 4px;
        }
        /* Visually hidden, not display: none: it stays the page heading for
           screen readers, while the logo is what the eye sees. */
        .header-title {
          position: absolute;
          width: 1px;
          height: 1px;
          padding: 0;
          margin: -1px;
          overflow: hidden;
          clip: rect(0, 0, 0, 0);
          white-space: nowrap;
          border: 0;
        }
        /* Lets the actions sit in the header's own row. DOM (and tab)
           order is unchanged. */
        .header-actions {
          display: contents;
        }
        /* Narrow: the drawer offers "New incognito chat" instead. */
        .incognito-toggle {
          display: none;
        }
        .incognito-strip {
          padding: 8px;
        }
        /* Closed: no shadow (it would bleed in at the left edge) and
           hidden once the slide-out ends, which also keeps its controls
           out of the tab order. Opening shows it at once. */
        .sidebar {
          position: fixed;
          top: 0;
          left: 0;
          width: min(320px, 85vw);
          height: 100%;
          z-index: 70;
          transform: translateX(-100%);
          visibility: hidden;
          box-shadow: none;
          transition:
            transform 200ms ease-out,
            box-shadow 200ms ease-out,
            visibility 0s linear 200ms;
        }
        .sidebar.sidebar-open {
          transform: translateX(0);
          visibility: visible;
          box-shadow: 4px 0 24px rgba(0, 0, 0, 0.12);
          transition:
            transform 200ms ease-out,
            box-shadow 200ms ease-out,
            visibility 0s;
        }
        /* On mobile, the manual-closed state must NOT also hide the sidebar
           via the desktop override — the drawer transform handles visibility. */
        .layout-sidebar-closed > .sidebar {
          display: flex;
        }
        .layout-sidebar-closed {
          grid-template-columns: 1fr;
        }
        .sidebar-backdrop {
          display: block;
        }
        /* Generous touch-targets inside the drawer. */
        .sidebar ::ng-deep .new-chat,
        .sidebar ::ng-deep .thread-row,
        .sidebar ::ng-deep .thread-main {
          min-height: 44px;
        }
        .sidebar ::ng-deep .icon-btn {
          min-width: 44px;
          min-height: 44px;
        }
      }
      /* Below 360 px one row cannot hold all the controls (WCAG 1.4.10, reflow at
         320 px): the header wraps again instead of overflowing sideways. */
      @media (max-width: 359px) {
        .header {
          flex-wrap: wrap;
          row-gap: 8px;
        }
        /* The line breaks on the logo's smallest width, so only controls that
           cannot fit even beside a squeezed logo move to a second row. */
        .header-logo {
          flex: 1 1 76px;
        }
      }
      /* Reduced motion: the drawer opens and closes at once (no slide, no
         shadow fade; closing also hides it at once), and the skip link
         appears without sliding in. */
      @media (prefers-reduced-motion: reduce) {
        .sidebar,
        .sidebar.sidebar-open,
        .skip-link {
          transition: none;
        }
      }
    `,
  ],
})
export class ChatPageComponent implements OnDestroy {
  readonly chat = inject(ChatService);
  protected readonly projectUploads = inject(ChatProjectUploads);
  protected readonly chatFiles = inject(ChatConversationFiles);
  protected readonly sharedUploads = inject(ChatSharedUploads);
  protected readonly incognito = inject(IncognitoService);
  /** A failed delete of a chat says why here (the chat stays on screen). */
  protected readonly threads = inject(ThreadsService);
  private readonly title = inject(Title);
  /** The one-time confirmation for the shared documents folder is open. */
  protected readonly sharedConfirmOpen = signal<boolean>(false);
  /** The folder the confirmation names; null when it could not be read. */
  protected readonly sharedFolder = signal<SharedFolder>(null);
  private readonly chatInput = viewChild(ChatInputComponent);
  protected readonly branding = inject(BrandingService);
  private readonly documentTools = inject(DocumentToolsService);
  private readonly i18n = inject(TranslocoService);
  private readonly language = inject(LanguageService);
  private readonly document = inject(DOCUMENT);
  private readonly host: ElementRef<HTMLElement> = inject(ElementRef);
  // Instantiating ConnectivityService activates the healthz poller.
  private readonly _connectivity = inject(ConnectivityService);
  /** This user's effective access; undefined until the capabilities settle, null without roles. */
  private readonly access = inject(CURRENT_ACCESS);

  /**
   * Document analysis is offered: always without roles, else when the role
   * grants it together with a usable chat mode (never on a disabled composer).
   */
  readonly documentsAllowed = computed<boolean>(() => documentsOffered(this.access()));
  /**
   * Files can be kept with this chat (#413): ChatConversationFiles.offered (projects, the
   * `documents` grant, not incognito), and no incognito chat is open.
   */
  readonly chatFilesOffered = computed<boolean>(
    () => this.chatFiles.offered() && !this.incognito.active(),
  );
  /** The composer offers "Calculate" (#319): projects are available and the agent calculates. */
  readonly calculateOffered = computed<boolean>(() => {
    const projects = this.chat.capabilities().projects;
    return projects?.available === true && projects.calculate === true;
  });

  /** Answers can be rated (#299): an administrator turned it on. Never in an incognito chat. */
  protected readonly feedbackOffered = computed<boolean>(
    () => this.chat.capabilities().feedback?.enabled === true && !this.incognito.active(),
  );

  /** A new chat without a message: the start screen shows. */
  protected readonly chatEmpty = computed<boolean>(
    () => this.chat.messages().length === 0 && !this.chat.loading(),
  );
  /** Where the next question gets its answer from, for the hint and the example questions. */
  protected readonly startScope = computed<StartScope>(() => {
    if (this.chat.askBlocked()) {
      return 'blocked';
    }
    if (this.incognito.active()) {
      return 'incognito';
    }
    return this.chat.projectId() === null ? 'all' : 'project';
  });
  /**
   * The "+" menu of a normal chat can add a file now: to this chat, to the inbox, or to the
   * shared documents. "Analyze a PDF (not saved)" adds nothing, so it does not count.
   */
  protected readonly canAddFile = computed<boolean>(
    () =>
      this.chatFilesOffered() || this.projectUploads.inboxDefault() || this.sharedUploads.offered(),
  );

  protected readonly mascot = inject(MascotService);
  private readonly lowViewport = mediaQuerySignal(LOW_VIEWPORT_QUERY);
  protected readonly mascotState = computed<MascotState>(() => {
    if (!this.branding.branding().mascot || this.lowViewport()) {
      return 'off';
    }
    return this.mascot.shown() ? 'shown' : 'hidden';
  });
  /** She walks off for a question that was just asked, and is simply gone in any other chat. */
  protected readonly cowPresence = computed<CowPresence>(() => {
    if (this.chatEmpty()) {
      return 'here';
    }
    return this.chat.messages().length > 0 && this.chat.streaming() ? 'leaving' : 'away';
  });
  /**
   * The cow is decoration, so her code is a chunk of its own that loads after the page. Not with
   * `@defer`: its runtime would add as much to the initial bundle as this keeps out of the page's.
   */
  protected readonly cowType = signal<Type<CowComponent> | null>(null);
  private readonly cowOutlet = viewChild(NgComponentOutlet<CowComponent>);

  // Document-tools state.
  private readonly _attachedFile = signal<File | null>(null);
  private readonly _availableTools = signal<DocumentTool[]>([]);
  private readonly _pickerOpen = signal<boolean>(false);
  private readonly _currentJobId = signal<string | null>(null);
  private readonly _docToolRunning = signal<boolean>(false);
  private readonly _docToolError = signal<I18nText | null>(null);
  private toolsLoaded = false;
  /**
   * The running document-tool job: the conversation it started in and the
   * handle that stops its polling. `null` while no job runs.
   */
  private docToolJob: { conversation: string | null; abort: AbortController } | null = null;

  readonly attachedFile = this._attachedFile.asReadonly();
  readonly availableTools = this._availableTools.asReadonly();
  readonly pickerOpen = this._pickerOpen.asReadonly();
  readonly currentJobId = this._currentJobId.asReadonly();
  readonly docToolRunning = this._docToolRunning.asReadonly();
  readonly docToolError = this._docToolError.asReadonly();
  /** The progress words in the active language (they follow a language switch). */
  readonly docToolWords = computed<string[]>(() => {
    this.language.lang();
    return DOC_TOOL_WORD_KEYS.map((key) => this.i18n.translate(key));
  });

  /**
   * The conversation on screen, identified by its first message. Opening
   * another thread, starting a new chat or deleting the thread replaces the
   * message list; answers, and a stream that gets saved as a new thread,
   * only extend it.
   */
  private readonly conversation = computed(() => this.chat.messages()[0]?.id ?? null);

  /**
   * Snippet shown in the citation panel. Two-way bound: the panel clears it
   * when the user closes it. Linked to the conversation on screen: when
   * another one replaces it (another thread, a new chat, the thread
   * deleted), the panel closes, as its source belonged to the one that went.
   */
  protected readonly activeSnippet = linkedSignal<string | null, Snippet | null>({
    source: this.conversation,
    computation: () => null,
  });

  /** Single shared image-lightbox instance, driven from three
   * surfaces: the message strip, the sources-list thumbnail rows, and the
   * citation panel's thumbnails (mirrors how `activeSnippet` drives the
   * citation panel itself, two-way bound the same way). */
  protected readonly activeImage = signal<SnippetImageRef | null>(null);

  /** True when the viewport is in the mobile/drawer breakpoint. */
  private readonly isMobile = mediaQuerySignal(DRAWER_LAYOUT_QUERY);

  /**
   * True below 1100 px: the citation panel is a modal overlay there. Wider,
   * it gets its own layout column beside the answer (`main-panel-column`).
   */
  protected readonly panelOverlay = mediaQuerySignal(PANEL_OVERLAY_QUERY);

  /**
   * Drawer-toggle sidebar state.
   *
   * `sidebarOpen` is the user-controlled "show drawer" signal. On viewports
   * ≤ 800 px the sidebar is hidden by default and the hamburger button toggles
   * it. On wider viewports the sidebar is visible by default; if the user
   * explicitly closes it, that "manual override" is remembered through
   * `_desktopManualClosed` so it stays closed across re-renders until they
   * open it again.
   *
   * Linked to the breakpoint: crossing it either way closes the drawer, so a
   * drawer opened on a narrow window never lingers into the desktop layout
   * and never re-appears pre-opened after a round trip.
   */
  private readonly _sidebarOpen = linkedSignal({
    source: this.isMobile,
    computation: () => false,
  });
  readonly sidebarOpen = this._sidebarOpen.asReadonly();
  /** Latches when the user explicitly closes the sidebar in desktop mode. */
  private readonly _desktopManualClosed = signal<boolean>(false);
  /** Control that had focus when the drawer opened (the menu button). */
  private drawerTrigger: HTMLElement | null = null;

  /**
   * Effective open-state for layout classes. On mobile this matches the raw
   * `sidebarOpen` flag (drawer in/out). On desktop, the sidebar is open
   * unless the user manually closed it.
   */
  readonly effectiveSidebarOpen = computed<boolean>(() => {
    if (this.isMobile()) {
      return this._sidebarOpen();
    }
    return !this._desktopManualClosed();
  });

  /**
   * Preset chip selection. Bumps a counter (so the same prompt
   * can be picked twice in a row) plus the value, both consumed by the
   * chat-input's `preset` input.
   */
  private readonly _preset = signal<ComposerText>({
    tick: 0,
    value: '',
  });

  /**
   * What the composer is reset to: the newest of the page's own presets and
   * a question ChatService gives back after a policy 403. Both only ever
   * move on (shared ticks), so the composer never falls back to an older
   * text.
   */
  readonly presetQuestion = computed<ComposerText>(() => {
    const own = this._preset();
    const restored = this.chat.composerRestore();
    return restored && restored.tick > own.tick ? restored : own;
  });

  constructor() {
    // A document-tool job answers into the conversation it started in: once
    // that conversation is off screen, stop the job instead of dropping its
    // result into another one.
    effect(() => {
      const conversation = this.conversation();
      if (this.docToolJob && this.docToolJob.conversation !== conversation) {
        this.cancelDocumentJob();
      }
    });
    afterRenderEffect(() => {
      if (this.mascotState() === 'shown' && untracked(this.cowType) === null) {
        import('../../components/cow/cow.component').then(
          (m) => this.cowType.set(m.CowComponent),
          // The chunk did not load: no cow, and nothing a user has to know.
          () => undefined,
        );
      }
    });
    // The open drawer covers the page, so keyboard focus goes with it: into
    // the drawer once it has rendered, back to the menu button once it
    // closes (see onDocumentKeydown for Tab in between).
    afterRenderEffect(() => {
      const open = this.isMobile() && this._sidebarOpen();
      untracked(() => (open ? this.focusIntoDrawer() : this.focusOutOfDrawer()));
    });
    // Entering or leaving an incognito chat drops a staged PDF: it belonged to the other chat.
    let incognitoBefore = false;
    effect(() => {
      const on = this.chat.incognito();
      if (on !== incognitoBefore) {
        incognitoBefore = on;
        untracked(() => {
          this._attachedFile.set(null);
          this._pickerOpen.set(false);
        });
      }
    });
    // The page title says when the chat is incognito, and returns to normal after it.
    let wasIncognito = false;
    effect(() => {
      const on = this.incognito.active();
      const product = this.branding.name();
      this.language.lang();
      if (!on && !wasIncognito) {
        return;
      }
      wasIncognito = on;
      const key = on ? 'shell.titles.incognito' : 'shell.titles.chat';
      untracked(() => this.title.setTitle(this.i18n.translate(key, { product })));
    });
    // A thread or "New chat" in the sidebar leaves the incognito chat, asking first when it
    // holds something. Captured before the sidebar's own handlers run.
    const onSidebarCapture = (event: MouseEvent): void => this.onSidebarCapture(event);
    this.host.nativeElement.addEventListener('click', onSidebarCapture, true);
    inject(DestroyRef).onDestroy(() =>
      this.host.nativeElement.removeEventListener('click', onSidebarCapture, true),
    );
  }

  ngOnDestroy(): void {
    this.cancelDocumentJob();
    // Leaving the page ends the incognito chat (incognitoCanDeactivate asked first).
    this.incognito.leave();
  }

  /** The header toggle: on starts a new incognito chat, off leaves it (asking first). */
  onIncognitoToggle(): void {
    if (this.incognito.active()) {
      void this.incognito.requestLeave();
    } else {
      void this.incognito.start();
    }
  }

  /** Leave in the strip. */
  onIncognitoLeave(): void {
    void this.incognito.requestLeave();
  }

  /** The composer's file item: the incognito session while it is on, else the project. */
  onAttachToProject(file: File): void {
    if (this.incognito.active()) {
      this.incognito.add(file);
    } else {
      this.projectUploads.add(file);
    }
  }

  /** Takes an incognito file away (it is deleted from Polder) and hands focus to the composer. */
  onRemoveIncognitoUpload(key: number): void {
    this.incognito.remove(key);
    this.host.nativeElement.querySelector<HTMLTextAreaElement>('textarea')?.focus();
  }

  /**
   * Capturing click on the page: a thread or "New chat" in the sidebar while the incognito
   * chat is on. Without content it leaves at once and the click goes on; with content the
   * click waits for the answer to "leave?" and is repeated after yes.
   */
  private onSidebarCapture(event: MouseEvent): void {
    if (!this.incognito.active()) {
      return;
    }
    const target = event.target as HTMLElement | null;
    const control = target?.closest<HTMLElement>(
      'pl-thread-sidebar .thread-main, pl-thread-sidebar [data-testid="new-chat-btn"]',
    );
    if (!control) {
      return;
    }
    if (!this.incognito.hasContent()) {
      this.incognito.leave();
      return;
    }
    event.preventDefault();
    event.stopPropagation();
    void this.incognito.requestLeave().then((ok) => {
      if (ok) {
        control.click();
      }
    });
  }

  /**
   * Toggle drawer (mobile) or hide-sidebar (desktop).
   * Centralised so the hamburger button works in both modes.
   */
  toggleSidebar(): void {
    if (this.isMobile()) {
      this._sidebarOpen.update((v) => !v);
    } else {
      // Desktop: flip manual-closed state.
      this._desktopManualClosed.update((v) => !v);
    }
  }

  closeSidebar(): void {
    this._sidebarOpen.set(false);
    if (!this.isMobile()) {
      this._desktopManualClosed.set(true);
    }
  }

  /**
   * Sidebar clicks the page reacts to:
   *   - "New chat" cancels a running document job, also when the chat
   *     was still empty and the conversation itself did not change.
   *   - On the drawer (mobile) layout, clicking a thread item or "New
   *     chat" closes the drawer. Desktop: the sidebar stays visible.
   */
  onSidebarClick(event: MouseEvent): void {
    const target = event.target as HTMLElement | null;
    if (!target) {
      return;
    }
    if (target.closest('[data-testid="new-chat-btn"]')) {
      this.cancelDocumentJob();
    }
    if (
      this.isMobile() &&
      target.closest(
        '.thread-main, [data-testid="new-chat-btn"], [data-testid="new-incognito-btn"]',
      )
    ) {
      this._sidebarOpen.set(false);
    }
  }

  /**
   * Document-level keydown (host listener) while the drawer is open: Escape
   * closes it, Tab and Shift+Tab stay inside it instead of reaching the page
   * it covers.
   */
  onDocumentKeydown(event: KeyboardEvent): void {
    if (!this.isMobile() || !this._sidebarOpen()) {
      return;
    }
    if (event.key === 'Escape') {
      this.onEscape();
      return;
    }
    const drawer = this.drawer();
    if (drawer) {
      trapTabKey(event, drawer);
    }
  }

  /** Escape anywhere in the document: closes the open drawer. */
  onEscape(): void {
    if (this.isMobile() && this._sidebarOpen()) {
      this._sidebarOpen.set(false);
    }
  }

  onCitationClick(payload: { messageId: string; ref: CitationRef }): void {
    const msg = this.chat.messages().find((m) => m.id === payload.messageId);
    if (!msg || !msg.snippets) {
      return;
    }
    // Id-style markers ([filesystem-2-19], [jira-3-0]) join directly on
    // Snippet.id — the marker text IS the id. An unresolvable click is a
    // no-op so it never closes a panel that is already open.
    if (payload.ref.id) {
      const snippet = msg.snippets.find((s) => s.id === payload.ref.id);
      if (snippet) {
        this.openCitation(snippet);
      }
      return;
    }
    // Legacy numeric [N] markers (older persisted answers): 1-based position
    // into the citations array, then resolve its snippetId.
    if (payload.ref.index === undefined || !msg.citations) {
      return;
    }
    const citation = msg.citations[payload.ref.index - 1];
    if (!citation) {
      return;
    }
    const snippet = msg.snippets.find((s) => s.id === citation.snippetId);
    if (snippet) {
      this.openCitation(snippet);
    }
  }

  onImageClick(ref: SnippetImageRef): void {
    this.activeImage.set(ref);
  }

  /**
   * Picking an example question lifts it into the composer textarea (no
   * auto-submit). The tick increments so a re-pick of the same chip still
   * fires the chat-input's effect.
   */
  onPromptPick(value: string): void {
    this._preset.set({ tick: nextComposerTick(), value });
    this.cowOutlet()?.componentInstance?.look();
  }

  /** Typing in the composer (its file fields fire `input` as well): the cow looks at it. */
  protected onComposerInput(event: Event): void {
    if (event.target instanceof HTMLTextAreaElement) {
      this.cowOutlet()?.componentInstance?.look();
    }
  }

  // ------------------------------------------------------- document tools

  onAttachFile(file: File): void {
    if (file.type !== ALLOWED_PDF_MIME) {
      this._docToolError.set(i18nText('errors.documents.onlyPdf'));
      return;
    }
    if (file.size > MAX_PDF_BYTES) {
      this._docToolError.set(
        i18nText('errors.documents.tooLarge', { maxMb: Math.round(MAX_PDF_BYTES / (1024 * 1024)) }),
      );
      return;
    }
    this._docToolError.set(null);
    this._attachedFile.set(file);
    // The picker opens as soon as the tools are known (at once after the first time): Enter
    // never stands between the file and its tool, so a typed question is always asked as a
    // question (#413).
    void this.ensureToolsLoaded().then(() => {
      if (this._attachedFile() === file && !this._docToolRunning()) {
        this._pickerOpen.set(true);
      }
    });
  }

  /** Asks once, naming the folder, before the first file goes to the shared documents. */
  async onSharedUploadConfirm(): Promise<void> {
    this.sharedFolder.set(await this.sharedUploads.folder());
    this.sharedConfirmOpen.set(true);
  }

  /** Yes: remembered, and the file picker opens within this click (a user gesture). */
  onSharedUploadConfirmed(): void {
    this.sharedConfirmOpen.set(false);
    this.sharedUploads.confirm();
    this.chatInput()?.openSharedFilePicker();
  }

  /** Takes a shared upload's chip away (the file stays) and hands focus to the composer. */
  onRemoveSharedUpload(key: number): void {
    this.sharedUploads.remove(key);
    this.host.nativeElement.querySelector<HTMLTextAreaElement>('textarea')?.focus();
  }

  /** Takes a file away from this chat (it is deleted) and hands focus to the composer. */
  onRemoveChatFile(key: number): void {
    this.chatFiles.remove(key);
    this.host.nativeElement.querySelector<HTMLTextAreaElement>('textarea')?.focus();
  }

  /** Takes a project upload's chip away and hands focus to the composer, so it is not lost. */
  onRemoveProjectUpload(key: number): void {
    this.projectUploads.remove(key);
    this.host.nativeElement.querySelector<HTMLTextAreaElement>('textarea')?.focus();
  }

  clearAttachedFile(): void {
    this._attachedFile.set(null);
  }

  clearDocToolError(): void {
    this._docToolError.set(null);
  }

  /**
   * Submit handler used by the chat-input: the question is always asked (a PDF for analysis
   * has its own picker). While a file of this chat is still on its way, the question waits
   * for it (#413).
   */
  onSubmitQuestion(question: string): void {
    this.ask(question);
  }

  /** A question for the picked sources only (#480); it waits for files only when they are picked. */
  onSubmitPicked({ question, picks }: PickedQuestion): void {
    this.ask(question, picks);
  }

  private ask(question: string, picks?: readonly SourcePick[]): void {
    const waitForFiles =
      this.chatFiles.pending() &&
      !this.incognito.active() &&
      (!picks || picks.includes('conversation'));
    this.chat.submit(
      question,
      'answer',
      waitForFiles ? (signal) => this.chatFiles.whenReady(signal) : undefined,
      picks,
    );
  }

  /**
   * A question sent with the composer's "Calculate" chip: a calculation over
   * the selected project's documents. An attached PDF plays no part in it.
   */
  onSubmitCalculation(question: string): void {
    this.chat.submit(question, 'calculate');
  }

  /** Cancel in the picker: the PDF is not analyzed, so it goes. */
  closePicker(): void {
    this._pickerOpen.set(false);
    this._attachedFile.set(null);
  }

  async onToolPick(toolId: string): Promise<void> {
    const file = this._attachedFile();
    if (!file) {
      this._pickerOpen.set(false);
      return;
    }
    const tool = this._availableTools().find((t) => t.id === toolId) ?? null;
    this._pickerOpen.set(false);
    this._docToolError.set(null);
    this._docToolRunning.set(true);
    // Cancelled on a new chat, a thread switch or leaving the page (see the
    // constructor, onSidebarClick and ngOnDestroy): polling then stops with
    // "analysis interrupted".
    const job = { conversation: this.conversation(), abort: new AbortController() };
    this.docToolJob = job;
    try {
      const ack = await this.documentTools.submit(file, toolId);
      this._currentJobId.set(ack.jobId);
      const status = await this.documentTools.pollJob(ack.jobId, job.abort.signal);
      if (job.conversation !== this.conversation()) {
        // The conversation changed after the last poll: same as a cancel.
        throw new DocumentToolsError(0, 'aborted');
      }
      if (status.status === 'error' || !status.result) {
        // The service's own reason is English free text: logged, not shown.
        if (status.error) {
          console.warn('[documents] analysis failed:', status.error);
        }
        this._docToolError.set(i18nText('errors.documents.failed'));
        return;
      }
      this.appendDocumentToolResultMessage(file, tool, status.result);
    } catch (err) {
      this._docToolError.set(this.describeDocToolError(err));
    } finally {
      this.docToolJob = null;
      this._currentJobId.set(null);
      this._docToolRunning.set(false);
      this._attachedFile.set(null);
    }
  }

  /** Shows `snippet` in the citation panel. */
  private openCitation(snippet: Snippet): void {
    this.activeSnippet.set(snippet);
  }

  /** The thread sidebar, which is the drawer on the mobile layout. */
  private drawer(): HTMLElement | null {
    return this.host.nativeElement.querySelector<HTMLElement>('pl-thread-sidebar');
  }

  /** Remembers who had focus (the menu button), then focuses the drawer's first control. */
  private focusIntoDrawer(): void {
    const drawer = this.drawer();
    if (!drawer || drawer.contains(this.document.activeElement)) {
      return;
    }
    this.drawerTrigger = currentFocus(this.document);
    focusableWithin(drawer)[0]?.focus();
  }

  /** Hands focus back to the menu button, if it is still in the closed drawer. */
  private focusOutOfDrawer(): void {
    const trigger = this.drawerTrigger;
    this.drawerTrigger = null;
    const drawer = this.drawer();
    if (drawer) {
      restoreFocus(trigger, drawer);
    }
  }

  /** Stops polling the running document-tool job, if there is one. */
  private cancelDocumentJob(): void {
    this.docToolJob?.abort.abort();
  }

  private appendDocumentToolResultMessage(
    file: File,
    tool: DocumentTool | null,
    result: NonNullable<Awaited<ReturnType<DocumentToolsService['pollJob']>>['result']>,
  ): void {
    const id =
      typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
        ? crypto.randomUUID()
        : `msg-${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
    const message: ChatMessage = {
      id,
      role: 'assistant',
      content: '',
      createdAt: Date.now(),
      kind: 'document-tool-result',
      documentToolResult: result,
      ...(tool ? { documentToolLabel: tool.label } : {}),
      ...(tool?.result ? { documentToolFields: tool.result.fields } : {}),
      documentFileName: file.name,
    };
    this.chat.appendDocumentToolMessage(message);
  }

  private async ensureToolsLoaded(): Promise<void> {
    if (this.toolsLoaded) {
      return;
    }
    try {
      const tools = await this.documentTools.listTools();
      this._availableTools.set(tools);
      this.toolsLoaded = true;
    } catch (err) {
      this._docToolError.set(
        this.describeDocToolError(err, i18nText('errors.documents.toolsUnavailable')),
      );
    }
  }

  /**
   * The text for a failed document-tool call: a policy 403 (reported by
   * DocumentToolsService, so the capabilities load again and the picker
   * goes), the API's error code or HTTP status, or the poll ending early.
   */
  private describeDocToolError(err: unknown, fallback?: I18nText): I18nText {
    if (err instanceof AccessDeniedError) {
      return accessDeniedText(err.body);
    }
    if (err instanceof DocumentToolsError && err.status === 0) {
      return i18nText(
        err.message === 'aborted' ? 'errors.documents.aborted' : 'errors.documents.timeout',
      );
    }
    if (err instanceof DocumentToolsError) {
      return errorText(err);
    }
    return fallback ?? errorText(err);
  }
}
