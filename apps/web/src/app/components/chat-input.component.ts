/**
 * Chat composer: a rounded box with an autosizing textarea above a toolbar.
 *
 * Behaviour:
 *   Enter            -> submit (if not disabled and content is non-empty)
 *   Shift+Enter      -> insert newline (default textarea behaviour)
 *   Enter while an input method composes text (IME) does not submit
 *   disabled=true    -> input + buttons non-interactive (request in flight)
 *
 * The toolbar has a "+" menu on the left (`pl-chat-input-menu`, only when it
 * has items) and one round action button on the right. The action button is
 * Send (an up arrow) and turns into Stop (a square) while an answer streams,
 * as the same element so keyboard focus survives the switch. Stop emits
 * `stopAnswer`; Enter while streaming does nothing and the text stays. When
 * the answer ends and the button had focus, focus moves to the textarea.
 *
 * With `chatFilesEnabled` (a normal chat whose files can be kept, #413) the
 * menu's first item is "Add to this chat (only you)", which opens its own
 * hidden file input (limited to `projectAccept`) and emits `attachToChat` with
 * the `File`; a file dropped onto the composer goes there too. The parent owns
 * the upload and its chips. Never in an incognito chat.
 *
 * With `attachEnabled` the menu offers "Analyze a PDF (not saved)", which
 * opens the hidden PDF input; selecting a PDF (or dropping one, while chat
 * files are off) emits an `attach` event with the `File`. The parent owns the
 * attached-file state (the file-pill above the composer and the tool picker,
 * which it opens at once). With `attachEnabled` false (the user's role
 * grants no document analysis) that item and its file input are gone, and
 * the drop-zone with it unless chat files take the drop.
 *
 * With `projectUpload` the menu also offers "Add to project <name> (only
 * you)", which opens a second hidden file input (limited to `projectAccept`)
 * and emits `attachToProject` with the `File`. Without a selected project
 * (`projectName` null) the item is shown unavailable, saying to choose one
 * under the box first, unless `inboxUpload` (ADR 0020): then it offers "Add to
 * my inbox (only you)" and emits `attachToProject` the same way. The parent
 * owns the upload and its chips. With `incognito` (#252) that item is "Add to
 * this incognito chat" and always available: the file goes to the incognito
 * session, never to a project.
 *
 * With `sharedUpload` (an administrator, ADR 0020) the menu also offers "Add
 * to shared documents (everyone can see it)", which opens a third hidden file
 * input (`sharedAccept`) and emits `attachToShared` with the `File`. Until
 * `sharedConfirmed` is true, picking it emits `sharedUploadConfirm` instead:
 * the parent asks once, naming the folder, and on yes calls
 * `openSharedFilePicker()` from inside the click on its confirm button (some
 * browsers open a file picker only within a user gesture).
 *
 * With `calculateEnabled` (the agent calculates, #319) the menu also offers
 * "Calculate", with a short hint. Without a selected project (`projectName`
 * null) it is shown unavailable, saying to choose one first. Picking it puts a
 * removable "Calculate" pill in the composer: the next question is sent as a
 * calculation (`submitCalculation` instead of `submitQuestion`), once; the
 * pill goes after that question, and when the project or the offer goes.
 *
 * Autosize grows the textarea between MIN_ROWS and MAX_ROWS (8) by toggling
 * `height: auto` then snapping to `scrollHeight`, after every render that
 * changed the text. No external libs.
 *
 * The placeholder names the assistant once its name is known
 * (ASSISTANT_NAME); the field's accessible label does not.
 */

import {
  Component,
  ElementRef,
  afterRenderEffect,
  computed,
  effect,
  inject,
  input,
  linkedSignal,
  output,
  signal,
  untracked,
  viewChild,
} from '@angular/core';
import { TranslocoPipe } from '@jsverse/transloco';

import { ASSISTANT_NAME } from '../services/assistant.util';
import { ChatInputMenuComponent, type ChatInputMenuItem } from './chat-input-menu.component';

/** Prompt lifted into the composer by the parent (onboarding chips). */
export interface ComposerPreset {
  tick: number;
  value: string;
}

const MAX_ROWS = 8;
const LINE_HEIGHT_PX = 24;
const VERTICAL_PADDING_PX = 8; // 4px top + 4px bottom
const MAX_HEIGHT_PX = MAX_ROWS * LINE_HEIGHT_PX + VERTICAL_PADDING_PX;

const ADD_TO_CHAT: ChatInputMenuItem = {
  id: 'add-to-chat',
  labelKey: 'chat.input.addToChat',
  hintKey: 'chat.input.addToChatHint',
  icon: 'project',
  testId: 'composer-add-to-chat',
};

const ANALYZE_PDF: ChatInputMenuItem = {
  id: 'analyze-pdf',
  labelKey: 'chat.input.analyzePdf',
  icon: 'document',
  testId: 'composer-attach',
};

const ADD_TO_PROJECT_ID = 'add-to-project';

const CALCULATE_ID = 'calculate';

const ADD_TO_SHARED: ChatInputMenuItem = {
  id: 'add-to-shared',
  labelKey: 'chat.input.addToShared',
  icon: 'shared',
  testId: 'composer-add-to-shared',
};

@Component({
  selector: 'pl-chat-input',
  imports: [TranslocoPipe, ChatInputMenuComponent],
  template: `
    <form
      class="composer"
      [class.composer-incognito]="incognito()"
      [class.composer-dragover]="dragOver()"
      (submit)="onSubmit($event)"
      (dragenter)="onDragEnter($event)"
      (dragover)="onDragOver($event)"
      (dragleave)="onDragLeave($event)"
      (drop)="onDrop($event)"
    >
      <label for="pl-chat-input-textarea" class="visually-hidden">
        {{ 'chat.input.label' | transloco }}
      </label>

      @if (calculateMode()) {
        <div class="mode-pill" data-testid="composer-calculate-pill">
          <span>{{ 'chat.input.calculatePill' | transloco }}</span>
          <button
            type="button"
            class="mode-pill-remove"
            data-testid="composer-calculate-remove"
            [attr.aria-label]="'chat.input.calculateRemove' | transloco"
            [attr.title]="'chat.input.calculateRemove' | transloco"
            (click)="removeCalculate()"
          >
            <svg
              xmlns="http://www.w3.org/2000/svg"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              stroke-width="2"
              stroke-linecap="round"
              width="14"
              height="14"
              aria-hidden="true"
            >
              <path d="M6 6l12 12M18 6L6 18" />
            </svg>
          </button>
        </div>
      }

      <textarea
        #textarea
        id="pl-chat-input-textarea"
        class="composer-textarea"
        [value]="value()"
        [disabled]="disabled()"
        [attr.aria-label]="'chat.input.label' | transloco"
        [attr.aria-disabled]="disabled() ? 'true' : 'false'"
        rows="1"
        [attr.placeholder]="placeholderKey() | transloco: { assistant: assistantName() }"
        (input)="onInput($event)"
        (keydown)="onKeydown($event)"
      ></textarea>

      <div class="composer-toolbar">
        @if (menuItems().length > 0) {
          <pl-chat-input-menu
            [items]="menuItems()"
            [disabled]="disabled()"
            (itemPick)="onMenuPick($event)"
          />
        }
        @if (attachEnabled()) {
          <!-- Opened from the menu, so it stays out of the tab order. -->
          <input
            #fileInput
            type="file"
            class="visually-hidden"
            tabindex="-1"
            data-testid="composer-file-input"
            [attr.aria-label]="'chat.input.fileInput' | transloco"
            accept="application/pdf"
            (change)="onFileChange($event)"
          />
        }
        @if (chatFilesOn()) {
          <input
            #chatFileInput
            type="file"
            class="visually-hidden"
            tabindex="-1"
            data-testid="composer-chat-file-input"
            [attr.aria-label]="'chat.input.chatFileInput' | transloco"
            [attr.accept]="projectAccept()"
            (change)="onChatFileChange($event)"
          />
        }
        @if (projectUpload()) {
          <input
            #projectFileInput
            type="file"
            class="visually-hidden"
            tabindex="-1"
            data-testid="composer-project-file-input"
            [attr.aria-label]="projectInputLabel() | transloco: { name: projectName() ?? '' }"
            [attr.accept]="projectAccept()"
            (change)="onProjectFileChange($event)"
          />
        }
        @if (sharedUpload()) {
          <input
            #sharedFileInput
            type="file"
            class="visually-hidden"
            tabindex="-1"
            data-testid="composer-shared-file-input"
            [attr.aria-label]="'chat.input.sharedFileInput' | transloco"
            [attr.accept]="sharedAccept()"
            (change)="onSharedFileChange($event)"
          />
        }
        <button
          #action
          type="button"
          class="composer-icon-btn composer-action"
          [attr.data-testid]="streaming() ? 'composer-stop' : 'composer-send'"
          [attr.aria-label]="(streaming() ? 'chat.input.stop' : 'chat.input.sendLabel') | transloco"
          [attr.title]="(streaming() ? 'chat.input.stop' : 'chat.input.sendLabel') | transloco"
          [disabled]="!streaming() && (disabled() || !canSubmit())"
          (click)="onAction()"
        >
          @if (streaming()) {
            <svg
              xmlns="http://www.w3.org/2000/svg"
              viewBox="0 0 24 24"
              fill="currentColor"
              width="18"
              height="18"
              aria-hidden="true"
            >
              <rect x="6" y="6" width="12" height="12" rx="2" />
            </svg>
          } @else {
            <svg
              xmlns="http://www.w3.org/2000/svg"
              viewBox="0 0 24 24"
              fill="none"
              stroke="currentColor"
              stroke-width="2.2"
              stroke-linecap="round"
              stroke-linejoin="round"
              width="20"
              height="20"
              aria-hidden="true"
            >
              <path d="M12 19V5M5 12l7-7 7 7" />
            </svg>
          }
        </button>
      </div>

      @if (dragOver()) {
        <div class="drop-overlay" aria-hidden="true">
          {{
            (chatFilesOn() ? 'chat.input.dropOverlayChat' : 'chat.input.dropOverlay') | transloco
          }}
        </div>
      }
    </form>
  `,
  styles: [
    `
      :host {
        display: block;
      }
      .composer {
        position: relative;
        display: flex;
        flex-direction: column;
        gap: 4px;
        padding: 8px 8px 8px 12px;
        border: 1px solid var(--pl-border);
        border-radius: 16px;
        background: var(--pl-bg-muted);
      }
      /* Incognito (#252): a dashed border says this box is not saved. */
      .composer.composer-incognito {
        border-style: dashed;
        border-color: var(--pl-fg-muted);
      }
      .mode-pill {
        display: inline-flex;
        align-items: center;
        align-self: flex-start;
        gap: 4px;
        padding: 2px 4px 2px 10px;
        border-radius: 999px;
        background: var(--pl-hover);
        color: var(--pl-fg);
        font-size: 0.85rem;
        font-weight: 500;
      }
      .mode-pill-remove {
        display: inline-flex;
        align-items: center;
        justify-content: center;
        width: 24px;
        height: 24px;
        padding: 0;
        border: none;
        border-radius: 50%;
        background: transparent;
        color: var(--pl-fg-muted);
        cursor: pointer;
      }
      .mode-pill-remove:hover,
      .mode-pill-remove:focus-visible {
        color: var(--pl-fg);
      }
      .composer-dragover {
        border-style: dashed;
        border-color: var(--pl-accent);
      }
      /* Focus in the text field puts the shared focus ring (global.css)
         around the whole composer box: the borderless field has no edge of
         its own to draw it on, so it drops its own outline below. */
      .composer:has(.composer-textarea:focus-visible) {
        outline: 2px solid var(--pl-focus-ring);
        outline-offset: 2px;
      }
      /* The field spans the box. 16px keeps iOS from zooming in on focus. A
         textarea's intrinsic width (from its default cols) would set the
         composer's minimum width and push it past a 320-360 px viewport:
         the percentage width drops that minimum to zero, and min-width lets
         it shrink. */
      .composer-textarea {
        width: 100%;
        min-width: 0;
        resize: none;
        border: none;
        outline: none;
        background: transparent;
        color: var(--pl-fg);
        font-family: var(--pl-font-body);
        font-size: 16px;
        line-height: ${LINE_HEIGHT_PX}px;
        padding: 4px;
        max-height: ${MAX_HEIGHT_PX}px;
        overflow-y: auto;
      }
      .composer-textarea::placeholder {
        color: var(--pl-fg-muted);
      }
      .composer-textarea:disabled {
        opacity: 0.6;
        cursor: not-allowed;
      }
      .composer-toolbar {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 8px;
      }
      .composer-icon-btn {
        display: inline-flex;
        align-items: center;
        justify-content: center;
        flex: 0 0 auto;
        width: 32px;
        height: 32px;
        padding: 0;
        border: none;
        border-radius: 50%;
        cursor: pointer;
      }
      /* Send and Stop: the same round button, so the action stays on the right
         even when the menu is absent. */
      .composer-action {
        margin-left: auto;
        background: var(--pl-accent);
        color: var(--pl-on-accent);
      }
      .composer-action:hover:not(:disabled) {
        filter: brightness(1.05);
      }
      .composer-action:disabled {
        opacity: 0.5;
        cursor: not-allowed;
      }
      @media (pointer: coarse) {
        .composer-icon-btn {
          width: 44px;
          height: 44px;
        }
      }
      .drop-overlay {
        position: absolute;
        inset: 0;
        display: flex;
        align-items: center;
        justify-content: center;
        background: rgba(0, 0, 0, 0.06);
        color: var(--pl-fg);
        font-size: 0.92rem;
        font-weight: 500;
        border-radius: 16px;
        pointer-events: none;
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
    `,
  ],
})
export class ChatInputComponent {
  protected readonly assistantName = inject(ASSISTANT_NAME);
  protected readonly placeholderKey = computed(() => {
    if (this.incognito()) {
      return 'chat.input.placeholderIncognito';
    }
    if (this.calculateMode()) {
      return 'chat.input.placeholderCalculate';
    }
    return this.assistantName() ? 'chat.input.placeholderNamed' : 'chat.input.placeholder';
  });

  readonly disabled = input<boolean>(false);
  /** An answer is streaming: the action button is Stop and Enter does not submit. */
  readonly streaming = input<boolean>(false);
  /** False hides the menu item and ignores dropped files (no document analysis). */
  readonly attachEnabled = input<boolean>(true);
  /** The menu offers "Add to this chat" and dropped files go there (#413); ignored in incognito. */
  readonly chatFilesEnabled = input<boolean>(false);
  /**
   * Onboarding chip lifts a prompt into the textarea by writing
   * to this input. The parent sends a new object per pick (with a bumped
   * `tick`), so picking the same prompt twice still resets the composer;
   * tick 0 is the parent's initial "no preset yet" state.
   */
  readonly preset = input<ComposerPreset | null>(null);
  /** The menu offers "Add to project" (projects are available for this user). */
  readonly projectUpload = input<boolean>(false);
  /** Name of the project the files would go to (the one "Answer from" shows), or null. */
  readonly projectName = input<string | null>(null);
  /** Without a project, the upload goes to the user's personal inbox (ADR 0020). */
  readonly inboxUpload = input<boolean>(false);
  /** The chosen project is the personal inbox: the menu and the file picker say so (#404). */
  readonly projectIsInbox = input<boolean>(false);
  /** A project is chosen but not available yet (not loaded, or gone): no inbox in its place. */
  readonly projectPending = input<boolean>(false);
  /** `accept` of the project file input: the extensions a project takes; null accepts any. */
  readonly projectAccept = input<string | null>(null);
  /** The menu offers "Add to shared documents" (an administrator, ADR 0020). */
  readonly sharedUpload = input<boolean>(false);
  /** The one-time confirmation for the shared folder was given. */
  readonly sharedConfirmed = input<boolean>(false);
  /** `accept` of the shared file input; null accepts any. */
  readonly sharedAccept = input<string | null>(null);
  /** The menu offers "Calculate" (projects available and the agent calculates, #319). */
  readonly calculateEnabled = input<boolean>(false);
  /**
   * An incognito chat (#252): dashed border, its own placeholder, and the project item
   * ("projectUpload") adds the file to the incognito session instead.
   */
  readonly incognito = input<boolean>(false);
  readonly submitQuestion = output<string>();
  /** Fires instead of `submitQuestion` for the question sent with the "Calculate" pill. */
  readonly submitCalculation = output<string>();
  /** Fires when the user picks (or drops) a file in the composer. */
  readonly attach = output<File>();
  /** Fires when the user picks or drops a file to keep with this chat (#413). */
  readonly attachToChat = output<File>();
  /** Fires when the user picks a file to add to the selected project. */
  readonly attachToProject = output<File>();
  /** Fires when the user picks a file to add to the shared documents folder. */
  readonly attachToShared = output<File>();
  /** Fires when the user picks "Add to shared documents" before confirming it once. */
  readonly sharedUploadConfirm = output<void>();
  /** Fires when the user presses Stop while an answer streams. */
  readonly stopAnswer = output<void>();

  /** Files can be added to this chat: offered, and not an incognito chat. */
  protected readonly chatFilesOn = computed<boolean>(
    () => this.chatFilesEnabled() && !this.incognito(),
  );

  /** A dropped file has somewhere to go. */
  private readonly dropEnabled = computed<boolean>(
    () => this.chatFilesOn() || this.attachEnabled(),
  );

  /** The screen reader name of the hidden project file input: it names the real target. */
  protected readonly projectInputLabel = computed<string>(() => {
    if (this.incognito()) {
      return 'chat.input.incognitoFileInput';
    }
    if (this.projectName() === null) {
      return this.inboxUpload() ? 'chat.input.inboxFileInput' : 'chat.input.projectFileInput';
    }
    return this.projectIsInbox() ? 'chat.input.inboxFileInput' : 'chat.input.projectFileInputNamed';
  });

  /** Entries of the "+" menu; the menu is gone when there are none. */
  readonly menuItems = computed<readonly ChatInputMenuItem[]>(() => {
    const items: ChatInputMenuItem[] = [];
    if (this.chatFilesOn()) {
      items.push(ADD_TO_CHAT);
    }
    if (this.attachEnabled()) {
      items.push(ANALYZE_PDF);
    }
    if (this.projectUpload() && this.incognito()) {
      items.push({
        id: ADD_TO_PROJECT_ID,
        labelKey: 'chat.input.addToIncognito',
        hintKey: 'chat.input.addToIncognitoHint',
        icon: 'project',
        testId: 'composer-add-to-incognito',
      });
    } else if (this.projectUpload()) {
      const name = this.projectName();
      items.push(
        name === null && this.projectPending()
          ? {
              id: ADD_TO_PROJECT_ID,
              labelKey: 'chat.input.addToProjectPending',
              icon: 'project',
              disabled: true,
              testId: 'composer-add-to-project',
            }
          : (name === null && this.inboxUpload()) || (name !== null && this.projectIsInbox())
            ? {
                id: ADD_TO_PROJECT_ID,
                labelKey: 'chat.input.addToInbox',
                icon: 'project',
                testId: 'composer-add-to-project',
              }
            : name === null
              ? {
                  id: ADD_TO_PROJECT_ID,
                  labelKey: 'chat.input.addToProjectNone',
                  icon: 'project',
                  disabled: true,
                  testId: 'composer-add-to-project',
                }
              : {
                  id: ADD_TO_PROJECT_ID,
                  labelKey: 'chat.input.addToProject',
                  labelParams: { name },
                  icon: 'project',
                  testId: 'composer-add-to-project',
                },
      );
    }
    if (this.calculateEnabled()) {
      const none = this.projectName() === null;
      items.push({
        id: CALCULATE_ID,
        labelKey: 'chat.input.calculate',
        hintKey: none ? 'chat.input.calculateNone' : 'chat.input.calculateHint',
        icon: 'calculate',
        disabled: none,
        testId: 'composer-calculate',
      });
    }
    if (this.sharedUpload()) {
      items.push(ADD_TO_SHARED);
    }
    return items;
  });

  /** A calculation can be asked now: it is offered and a project is selected. */
  private readonly calculateAvailable = computed<boolean>(
    () => this.calculateEnabled() && this.projectName() !== null,
  );

  /**
   * The "Calculate" pill is on: the next question is a calculation. Starts off
   * again whenever a calculation stops being available (no project, no offer).
   */
  readonly calculateMode = linkedSignal<boolean, boolean>({
    source: this.calculateAvailable,
    computation: () => false,
  });

  /**
   * Composer text: typing writes it locally, and every new `preset` resets
   * it to the preset's prompt.
   */
  readonly value = linkedSignal<ComposerPreset | null, string>({
    source: this.preset,
    computation: (preset, previous) =>
      preset && preset.tick !== 0 ? preset.value : (previous?.value ?? ''),
  });
  readonly dragOver = signal<boolean>(false);
  readonly textarea = viewChild<ElementRef<HTMLTextAreaElement>>('textarea');
  readonly fileInput = viewChild<ElementRef<HTMLInputElement>>('fileInput');
  readonly chatFileInput = viewChild<ElementRef<HTMLInputElement>>('chatFileInput');
  readonly projectFileInput = viewChild<ElementRef<HTMLInputElement>>('projectFileInput');
  readonly sharedFileInput = viewChild<ElementRef<HTMLInputElement>>('sharedFileInput');
  private readonly action = viewChild<ElementRef<HTMLButtonElement>>('action');

  private wasStreaming = false;
  /** Set when an answer ended while the action button had focus. */
  private readonly restoreFocus = signal<boolean>(false);

  constructor() {
    // Autosize once the new text is in the DOM: after typing, a preset, or
    // the reset after a submit.
    afterRenderEffect(() => {
      this.value();
      untracked(() => this.autosize());
    });
    // A chip pick focuses the composer with the caret after the
    // inserted prompt. Runs after the render that wrote the preset's value
    // into the textarea, so the caret lands at its real end.
    afterRenderEffect(() => {
      const preset = this.preset();
      if (!preset || preset.tick === 0) {
        return;
      }
      const ta = untracked(this.textarea)?.nativeElement;
      if (!ta) {
        return;
      }
      ta.focus();
      const len = ta.value.length;
      ta.setSelectionRange(len, len);
    });
    // The action button had focus when the answer ended (it was Stop and is
    // Send again, usually disabled): hand focus to the textarea. The check
    // runs before the render that changes the button, the focus move after it.
    effect(() => {
      const streaming = this.streaming();
      untracked(() => {
        const button = this.action()?.nativeElement;
        if (
          this.wasStreaming &&
          !streaming &&
          button &&
          button.ownerDocument.activeElement === button
        ) {
          this.restoreFocus.set(true);
        }
        this.wasStreaming = streaming;
      });
    });
    afterRenderEffect(() => {
      if (!this.restoreFocus()) {
        return;
      }
      untracked(() => {
        this.textarea()?.nativeElement.focus();
        this.restoreFocus.set(false);
      });
    });
  }

  canSubmit(): boolean {
    return this.value().trim().length > 0;
  }

  onInput(event: Event): void {
    const ta = event.target as HTMLTextAreaElement;
    this.value.set(ta.value);
  }

  onKeydown(event: KeyboardEvent): void {
    // Enter that confirms an input-method (IME) composition is not a submit.
    // keyCode 229 covers browsers that report it after composition ended.
    if (event.isComposing || event.keyCode === 229) {
      return;
    }
    if (event.key !== 'Enter') {
      return;
    }
    if (event.shiftKey) {
      // Allow newline.
      return;
    }
    event.preventDefault();
    this.trySubmit();
  }

  onSubmit(event: Event): void {
    event.preventDefault();
    this.trySubmit();
  }

  /** The round button: Stop while an answer streams, else Send. */
  onAction(): void {
    if (this.streaming()) {
      this.stopAnswer.emit();
      this.textarea()?.nativeElement.focus();
      return;
    }
    this.trySubmit();
  }

  onMenuPick(id: string): void {
    switch (id) {
      case ADD_TO_CHAT.id:
        this.onChatAttachClick();
        break;
      case ANALYZE_PDF.id:
        this.onAttachClick();
        break;
      case ADD_TO_PROJECT_ID:
        this.onProjectAttachClick();
        break;
      case CALCULATE_ID:
        if (!this.disabled() && this.calculateAvailable()) {
          this.calculateMode.set(true);
          this.textarea()?.nativeElement.focus();
        }
        break;
      case ADD_TO_SHARED.id:
        if (this.sharedConfirmed()) {
          this.openSharedFilePicker();
        } else if (!this.disabled() && this.sharedUpload()) {
          this.sharedUploadConfirm.emit();
        }
        break;
    }
  }

  /** Takes the "Calculate" pill away: the next question is an ordinary one. */
  removeCalculate(): void {
    this.calculateMode.set(false);
    this.textarea()?.nativeElement.focus();
  }

  /** Opens the shared file input; call it from inside a user gesture (see the file comment). */
  openSharedFilePicker(): void {
    if (this.disabled() || !this.sharedUpload()) {
      return;
    }
    const input = this.sharedFileInput()?.nativeElement;
    if (!input) {
      return;
    }
    input.value = '';
    input.click();
  }

  onSharedFileChange(event: Event): void {
    const input = event.target as HTMLInputElement;
    const file = input.files?.[0];
    if (file) {
      this.attachToShared.emit(file);
    }
  }

  // ---------------------------------------------------- Attach pad

  onAttachClick(): void {
    if (this.disabled() || !this.attachEnabled()) {
      return;
    }
    const input = this.fileInput()?.nativeElement;
    if (!input) {
      return;
    }
    // Reset so picking the same file again still fires `change`.
    input.value = '';
    input.click();
  }

  onChatAttachClick(): void {
    if (this.disabled() || !this.chatFilesOn()) {
      return;
    }
    const input = this.chatFileInput()?.nativeElement;
    if (!input) {
      return;
    }
    input.value = '';
    input.click();
  }

  onChatFileChange(event: Event): void {
    const input = event.target as HTMLInputElement;
    const file = input.files?.[0];
    if (file) {
      this.attachToChat.emit(file);
    }
  }

  onProjectAttachClick(): void {
    const target = this.incognito() || this.projectName() !== null || this.inboxUpload();
    if (this.disabled() || !this.projectUpload() || !target) {
      return;
    }
    const input = this.projectFileInput()?.nativeElement;
    if (!input) {
      return;
    }
    input.value = '';
    input.click();
  }

  onProjectFileChange(event: Event): void {
    const input = event.target as HTMLInputElement;
    const file = input.files?.[0];
    if (file) {
      this.attachToProject.emit(file);
    }
  }

  onFileChange(event: Event): void {
    const input = event.target as HTMLInputElement;
    const file = input.files?.[0];
    if (file) {
      this.attach.emit(file);
    }
  }

  onDragEnter(event: DragEvent): void {
    if (this.disabled() || !this.dropEnabled()) {
      return;
    }
    if (!this.hasFiles(event)) {
      return;
    }
    event.preventDefault();
    this.dragOver.set(true);
  }

  onDragOver(event: DragEvent): void {
    if (this.disabled() || !this.dropEnabled()) {
      return;
    }
    if (!this.hasFiles(event)) {
      return;
    }
    event.preventDefault();
    if (event.dataTransfer) {
      event.dataTransfer.dropEffect = 'copy';
    }
    if (!this.dragOver()) {
      this.dragOver.set(true);
    }
  }

  onDragLeave(event: DragEvent): void {
    // Only clear when leaving the composer element itself (not just hopping
    // between child nodes). `relatedTarget` is null when leaving the window.
    const related = event.relatedTarget as Node | null;
    const composer = event.currentTarget as HTMLElement;
    if (related && composer.contains(related)) {
      return;
    }
    this.dragOver.set(false);
  }

  /** A dropped file: kept with this chat when it can be, else analyzed (a PDF). */
  onDrop(event: DragEvent): void {
    if (this.disabled() || !this.dropEnabled()) {
      this.dragOver.set(false);
      return;
    }
    event.preventDefault();
    this.dragOver.set(false);
    const file = event.dataTransfer?.files?.[0];
    if (!file) {
      return;
    }
    if (this.chatFilesOn()) {
      this.attachToChat.emit(file);
    } else {
      this.attach.emit(file);
    }
  }

  private hasFiles(event: DragEvent): boolean {
    const types = event.dataTransfer?.types;
    if (!types) {
      return false;
    }
    // `DataTransferItemList` exposes a `contains`-shaped polyfill via Array;
    // older browsers expose only `length`. Cover both.
    if (typeof (types as unknown as string[]).includes === 'function') {
      return (types as unknown as string[]).includes('Files');
    }
    for (let i = 0; i < types.length; i++) {
      if (types[i] === 'Files') {
        return true;
      }
    }
    return false;
  }

  private trySubmit(): void {
    if (this.streaming() || this.disabled() || !this.canSubmit()) {
      return;
    }
    const text = this.value().trim();
    if (this.calculateMode() && this.calculateAvailable()) {
      // One question per pick: the pill goes with it.
      this.calculateMode.set(false);
      this.submitCalculation.emit(text);
    } else {
      this.submitQuestion.emit(text);
    }
    this.value.set('');
  }

  private autosize(): void {
    const ta = this.textarea()?.nativeElement;
    if (!ta) {
      return;
    }
    ta.style.height = 'auto';
    const next = Math.min(ta.scrollHeight, MAX_HEIGHT_PX);
    ta.style.height = `${next}px`;
  }
}
