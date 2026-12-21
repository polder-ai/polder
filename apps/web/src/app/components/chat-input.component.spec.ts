/**
 * Unit test for `ChatInputComponent`'s controls: the "+" menu with its hidden
 * file input, and the round Send/Stop button.
 *
 * The hidden file input is opened from the menu, so it must not be a second
 * (invisible) tab stop, yet keep its accessible name for assistive tech that
 * reaches it directly. Send and Stop are one element, so focus survives the
 * switch; Enter never submits during IME composition or while streaming.
 */

import { ComponentFixture, TestBed } from '@angular/core/testing';

import { LANG_STORAGE_KEY } from '../i18n/i18n.config';
import { LanguageService } from '../i18n/language.service';
import { ASSISTANT_NAME } from '../services/assistant.util';
import { ChatInputComponent } from './chat-input.component';

describe('ChatInputComponent controls', () => {
  let fixture: ComponentFixture<ChatInputComponent>;
  let sent: string[];
  let attached: File[];
  let stops: number;

  function root(): HTMLElement {
    return fixture.nativeElement as HTMLElement;
  }

  function q<T extends HTMLElement>(testId: string): T | null {
    return root().querySelector<T>(`[data-testid="${testId}"]`);
  }

  function textarea(): HTMLTextAreaElement {
    return root().querySelector('#pl-chat-input-textarea') as HTMLTextAreaElement;
  }

  async function render(): Promise<void> {
    fixture.detectChanges();
    await fixture.whenStable();
    fixture.detectChanges();
  }

  async function build(inputs: Record<string, unknown> = {}): Promise<void> {
    TestBed.configureTestingModule({ imports: [ChatInputComponent] });
    fixture = TestBed.createComponent(ChatInputComponent);
    for (const [name, value] of Object.entries(inputs)) {
      fixture.componentRef.setInput(name, value);
    }
    sent = [];
    attached = [];
    stops = 0;
    fixture.componentInstance.submitQuestion.subscribe((text) => sent.push(text));
    fixture.componentInstance.attach.subscribe((file) => attached.push(file));
    fixture.componentInstance.stopAnswer.subscribe(() => stops++);
    await render();
  }

  async function type(text: string): Promise<void> {
    textarea().value = text;
    textarea().dispatchEvent(new Event('input'));
    await render();
  }

  function pressEnter(init: KeyboardEventInit = {}): KeyboardEvent {
    const event = new KeyboardEvent('keydown', { key: 'Enter', cancelable: true, ...init });
    textarea().dispatchEvent(event);
    return event;
  }

  describe('assistant name', () => {
    afterEach(() => localStorage.removeItem(LANG_STORAGE_KEY));

    it.each([
      ['en', null, 'Ask your question...', 'Ask a question'],
      ['en', "Anne-Marie O'Neil Jr.", "Ask Anne-Marie O'Neil Jr. a question…", 'Ask a question'],
      ['en', '<b>x</b>', 'Ask <b>x</b> a question…', 'Ask a question'],
      ['nl', null, 'Stel je vraag...', 'Stel een vraag'],
      ['nl', "Anne-Marie O'Neil Jr.", "Stel Anne-Marie O'Neil Jr. een vraag…", 'Stel een vraag'],
      ['nl', '<b>x</b>', 'Stel <b>x</b> een vraag…', 'Stel een vraag'],
    ] as const)('placeholder in %s with the name %s', async (lang, name, placeholder, label) => {
      await build();
      TestBed.inject(LanguageService).set(lang);
      TestBed.inject(ASSISTANT_NAME).set(name);
      await render();
      expect(textarea().getAttribute('placeholder')).toBe(placeholder);
      // The accessible label stays neutral.
      expect(textarea().getAttribute('aria-label')).toBe(label);
      expect(root().querySelector('b')).toBeNull();
    });
  });

  describe('attach', () => {
    it('keeps the hidden file input out of the tab order but labelled', async () => {
      await build();
      const fileInput = q<HTMLInputElement>('composer-file-input')!;
      expect(fileInput.tabIndex).toBe(-1);
      expect(fileInput.getAttribute('aria-label')).toBe('Choose PDF file');
    });

    it('has no menu and no file input without document analysis', async () => {
      await build({ attachEnabled: false });
      expect(q('composer-more')).toBeNull();
      expect(q('composer-attach')).toBeNull();
      expect(q('composer-file-input')).toBeNull();
      // Send stays, and stays on the right.
      expect(q('composer-send')).not.toBeNull();
    });

    it('opens the file picker synchronously from the menu item', async () => {
      await build();
      const fileInput = q<HTMLInputElement>('composer-file-input')!;
      let opened = 0;
      // Replace the native picker so the test never opens a dialog.
      fileInput.click = () => {
        opened++;
      };
      q<HTMLButtonElement>('composer-more')!.click();
      await render();
      expect(opened).toBe(0);

      q<HTMLButtonElement>('composer-attach')!.click();
      expect(opened).toBe(1);
    });

    it('does not open the file picker while disabled', async () => {
      await build({ disabled: true });
      const fileInput = q<HTMLInputElement>('composer-file-input')!;
      let opened = 0;
      fileInput.click = () => {
        opened++;
      };
      fixture.componentInstance.onMenuPick('analyze-pdf');
      expect(opened).toBe(0);
      expect(q<HTMLButtonElement>('composer-more')!.disabled).toBe(true);
    });

    describe('add to project', () => {
      function menuTexts(): string[] {
        return Array.from(root().querySelectorAll('[role="menuitem"]')).map(
          (el) => el.textContent?.trim() ?? '',
        );
      }

      it('offers both entries, the project one naming the selected project', async () => {
        await build({ projectUpload: true, projectName: 'Contracts' });
        expect(menuTexts()).toEqual([
          'Analyze a PDF (not saved)',
          'Add to project Contracts (only you)',
        ]);
        expect(q('composer-add-to-project')!.getAttribute('aria-disabled')).toBeNull();
      });

      it('offers the personal inbox when no project is selected and uploads go there (ADR 0020)', async () => {
        await build({ projectUpload: true, projectName: null, inboxUpload: true });
        expect(menuTexts()[1]).toBe('Add to my inbox (only you)');
        expect(q('composer-add-to-project')!.getAttribute('aria-disabled')).toBeNull();
        let opened = 0;
        q<HTMLInputElement>('composer-project-file-input')!.click = () => {
          opened++;
        };
        q<HTMLButtonElement>('composer-more')!.click();
        await render();
        q<HTMLButtonElement>('composer-add-to-project')!.click();
        expect(opened).toBe(1);
      });

      it.each([
        [{ projectName: 'Contracts' }, 'Choose a file to add to project Contracts'],
        [{ projectName: null, inboxUpload: true }, 'Choose a file to add to your inbox'],
        [{ projectName: 'My inbox', projectIsInbox: true }, 'Choose a file to add to your inbox'],
        [{ projectName: null, incognito: true }, 'Choose a file to add to this incognito chat'],
      ])(
        'names the real target of the file picker for a screen reader (#404): %j',
        async (inputs, expected) => {
          await build({ projectUpload: true, ...inputs });
          expect(
            q<HTMLInputElement>('composer-project-file-input')!.getAttribute('aria-label'),
          ).toBe(expected);
        },
      );

      it('words the menu entry of a chosen inbox as the inbox, not as a project (#404)', async () => {
        await build({ projectUpload: true, projectName: 'My inbox', projectIsInbox: true });
        expect(menuTexts()[1]).toBe('Add to my inbox (only you)');
      });

      it('says a chosen project is not available yet, and is not the inbox then (#404)', async () => {
        await build({
          projectUpload: true,
          projectName: null,
          inboxUpload: false,
          projectPending: true,
        });
        expect(menuTexts()[1]).toBe(
          'Add to a project (the project you chose is not available yet)',
        );
        expect(q('composer-add-to-project')!.getAttribute('aria-disabled')).toBe('true');
      });

      it('shows the project entry unavailable, with the reason, when no project is selected', async () => {
        await build({ projectUpload: true, projectName: null });
        expect(menuTexts()[1]).toBe('Add to a project (first choose one under the box)');
        expect(q('composer-add-to-project')!.getAttribute('aria-disabled')).toBe('true');
        let opened = 0;
        q<HTMLInputElement>('composer-project-file-input')!.click = () => {
          opened++;
        };
        q<HTMLButtonElement>('composer-more')!.click();
        await render();
        q<HTMLButtonElement>('composer-add-to-project')!.click();
        expect(opened).toBe(0);
      });

      it('is offered without the document tools too', async () => {
        await build({ attachEnabled: false, projectUpload: true, projectName: 'HR' });
        expect(menuTexts()).toEqual(['Add to project HR (only you)']);
      });

      it('is gone, with its file input, when projects are not available', async () => {
        await build({ attachEnabled: false, projectUpload: false });
        expect(q('composer-more')).toBeNull();
        expect(q('composer-project-file-input')).toBeNull();
      });

      it('opens its own file input, limited to what a project takes, from the menu item', async () => {
        await build({ projectUpload: true, projectName: 'Contracts', projectAccept: '.pdf,.txt' });
        const input = q<HTMLInputElement>('composer-project-file-input')!;
        expect(input.tabIndex).toBe(-1);
        expect(input.getAttribute('accept')).toBe('.pdf,.txt');
        expect(input.getAttribute('aria-label')).toBe('Choose a file to add to project Contracts');
        let opened = 0;
        input.click = () => {
          opened++;
        };
        q<HTMLButtonElement>('composer-more')!.click();
        await render();
        q<HTMLButtonElement>('composer-add-to-project')!.click();
        expect(opened).toBe(1);
      });

      it('emits attachToProject, not attach, for the chosen file', async () => {
        await build({ projectUpload: true, projectName: 'Contracts' });
        const projectFiles: File[] = [];
        fixture.componentInstance.attachToProject.subscribe((file) => projectFiles.push(file));
        const file = new File(['x'], 'a.txt');
        const input = q<HTMLInputElement>('composer-project-file-input')!;
        Object.defineProperty(input, 'files', { value: [file] });
        input.dispatchEvent(new Event('change'));
        expect(projectFiles).toEqual([file]);
        expect(attached).toEqual([]);
      });

      it('does not open the picker while the composer is disabled', async () => {
        await build({ projectUpload: true, projectName: 'Contracts', disabled: true });
        let opened = 0;
        q<HTMLInputElement>('composer-project-file-input')!.click = () => {
          opened++;
        };
        fixture.componentInstance.onMenuPick('add-to-project');
        expect(opened).toBe(0);
      });
    });

    describe('calculate (#319)', () => {
      let calculations: string[];

      async function buildCalc(inputs: Record<string, unknown>): Promise<void> {
        await build({ calculateEnabled: true, ...inputs });
        calculations = [];
        fixture.componentInstance.submitCalculation.subscribe((text) => calculations.push(text));
      }

      async function pickCalculate(): Promise<void> {
        q<HTMLButtonElement>('composer-more')!.click();
        await render();
        q<HTMLButtonElement>('composer-calculate')!.click();
        await render();
      }

      it('is offered with a short hint only with calculateEnabled', async () => {
        await buildCalc({ attachEnabled: false, projectName: 'Prices' });
        const item = q('composer-calculate')!;
        expect(item.textContent).toContain('Calculate');
        expect(item.querySelector('.menu-item-hint')?.textContent?.trim()).toBe(
          'First version: average, total, lowest or highest across the project’s documents',
        );
        expect(item.getAttribute('aria-disabled')).toBeNull();
      });

      it('is not offered without calculateEnabled', async () => {
        await build({ attachEnabled: true, projectName: 'Prices' });
        expect(q('composer-calculate')).toBeNull();
      });

      it('is shown unavailable without a selected project, and picking it does nothing', async () => {
        await buildCalc({ projectName: null });
        const item = q('composer-calculate')!;
        expect(item.getAttribute('aria-disabled')).toBe('true');
        expect(item.textContent).toContain('First choose a project under the box');
        await pickCalculate();
        expect(q('composer-calculate-pill')).toBeNull();
      });

      it('puts a pill in the composer and sends the next question as a calculation, once', async () => {
        await buildCalc({ projectName: 'Prices' });
        await pickCalculate();
        expect(q('composer-calculate-pill')?.textContent).toContain('Calculate');
        expect(textarea().getAttribute('placeholder')).toContain('What should be calculated?');

        await type('average price of item X');
        pressEnter();
        await render();
        expect(calculations).toEqual(['average price of item X']);
        expect(sent).toEqual([]);
        expect(q('composer-calculate-pill')).toBeNull();

        await type('and the notes?');
        pressEnter();
        expect(sent).toEqual(['and the notes?']);
        expect(calculations).toHaveLength(1);
      });

      it('takes the pill away with its remove button', async () => {
        await buildCalc({ projectName: 'Prices' });
        await pickCalculate();
        const remove = q<HTMLButtonElement>('composer-calculate-remove')!;
        expect(remove.getAttribute('aria-label')).toBe('Remove Calculate');
        remove.click();
        await render();
        expect(q('composer-calculate-pill')).toBeNull();
        await type('a question');
        pressEnter();
        expect(sent).toEqual(['a question']);
        expect(calculations).toEqual([]);
      });

      it('drops the pill when the project is no longer selected', async () => {
        await buildCalc({ projectName: 'Prices' });
        await pickCalculate();
        fixture.componentRef.setInput('projectName', null);
        await render();
        expect(q('composer-calculate-pill')).toBeNull();
        fixture.componentRef.setInput('projectName', 'Prices');
        await render();
        expect(q('composer-calculate-pill')).toBeNull();
      });
    });

    describe('add to shared documents (ADR 0020)', () => {
      function menuTexts(): string[] {
        return Array.from(root().querySelectorAll('[role="menuitem"]')).map(
          (el) => el.textContent?.trim() ?? '',
        );
      }

      async function pick(): Promise<void> {
        q<HTMLButtonElement>('composer-more')!.click();
        await render();
        q<HTMLButtonElement>('composer-add-to-shared')!.click();
      }

      it('is offered last, saying everyone can see it, only with sharedUpload', async () => {
        await build({ projectUpload: true, projectName: 'HR', sharedUpload: true });
        expect(menuTexts()).toEqual([
          'Analyze a PDF (not saved)',
          'Add to project HR (only you)',
          'Add to shared documents (everyone can see it)',
        ]);
        expect(q('composer-shared-file-input')!.getAttribute('aria-label')).toBe(
          'Choose a file to add to the shared documents',
        );
      });

      it('is gone, with its file input, without sharedUpload', async () => {
        await build({ sharedUpload: false });
        expect(q('composer-add-to-shared')).toBeNull();
        expect(q('composer-shared-file-input')).toBeNull();
      });

      it('asks for the confirmation first, without opening the picker', async () => {
        await build({ sharedUpload: true, sharedConfirmed: false });
        let asked = 0;
        let opened = 0;
        fixture.componentInstance.sharedUploadConfirm.subscribe(() => asked++);
        q<HTMLInputElement>('composer-shared-file-input')!.click = () => {
          opened++;
        };
        await pick();
        expect(asked).toBe(1);
        expect(opened).toBe(0);

        // The parent's confirm button then opens it, within its own click.
        fixture.componentInstance.openSharedFilePicker();
        expect(opened).toBe(1);
      });

      it('opens the picker at once once confirmed, and emits attachToShared for the file', async () => {
        await build({ sharedUpload: true, sharedConfirmed: true, sharedAccept: '.pdf' });
        const input = q<HTMLInputElement>('composer-shared-file-input')!;
        expect(input.getAttribute('accept')).toBe('.pdf');
        let opened = 0;
        input.click = () => {
          opened++;
        };
        await pick();
        expect(opened).toBe(1);

        const shared: File[] = [];
        fixture.componentInstance.attachToShared.subscribe((file) => shared.push(file));
        const file = new File(['x'], 'a.pdf');
        Object.defineProperty(input, 'files', { value: [file] });
        input.dispatchEvent(new Event('change'));
        expect(shared).toEqual([file]);
        expect(attached).toEqual([]);
      });

      it('does not open the picker while the composer is disabled', async () => {
        await build({ sharedUpload: true, sharedConfirmed: true, disabled: true });
        let opened = 0;
        q<HTMLInputElement>('composer-shared-file-input')!.click = () => {
          opened++;
        };
        fixture.componentInstance.onMenuPick('add-to-shared');
        fixture.componentInstance.openSharedFilePicker();
        expect(opened).toBe(0);
      });
    });

    it('emits attach for a PDF dropped on the composer', async () => {
      await build();
      const file = new File(['%PDF'], 'a.pdf', { type: 'application/pdf' });
      const drop = new Event('drop', { bubbles: true, cancelable: true });
      Object.defineProperty(drop, 'dataTransfer', { value: { files: [file], types: ['Files'] } });
      root().querySelector('form.composer')!.dispatchEvent(drop);
      expect(attached).toEqual([file]);
    });

    describe('add to this chat (#413)', () => {
      let toChat: File[];

      async function buildChat(inputs: Record<string, unknown> = {}): Promise<void> {
        await build({ chatFilesEnabled: true, projectAccept: '.pdf,.txt', ...inputs });
        toChat = [];
        fixture.componentInstance.attachToChat.subscribe((file) => toChat.push(file));
      }

      /** Each item's label, and its hint after a " | ". */
      function menuTexts(): string[] {
        return Array.from(root().querySelectorAll('[role="menuitem"]')).map((el) => {
          const parts = el.querySelectorAll('.menu-item-text > span');
          return parts.length > 0
            ? Array.from(parts, (part) => part.textContent?.trim() ?? '').join(' | ')
            : (el.textContent?.trim() ?? '');
        });
      }

      function drop(file: File): void {
        const event = new Event('drop', { bubbles: true, cancelable: true });
        Object.defineProperty(event, 'dataTransfer', {
          value: { files: [file], types: ['Files'] },
        });
        root().querySelector('form.composer')!.dispatchEvent(event);
      }

      it('comes first, with its hint, before "Analyze a PDF (not saved)"', async () => {
        await buildChat({ projectUpload: true, projectName: 'Contracts' });
        expect(menuTexts()).toEqual([
          'Add to this chat (only you) | Kept with this chat until the chat is deleted',
          'Analyze a PDF (not saved)',
          'Add to project Contracts (only you)',
        ]);
      });

      it('says the same in Dutch', async () => {
        await buildChat();
        TestBed.inject(LanguageService).set('nl');
        await render();
        expect(menuTexts()).toEqual([
          'Toevoegen aan dit gesprek (alleen jij) | Blijft bij dit gesprek tot het gesprek wordt verwijderd',
          'PDF analyseren (niet bewaard)',
        ]);
        localStorage.removeItem(LANG_STORAGE_KEY);
      });

      it('opens its own file input, limited to what a project takes, and emits attachToChat', async () => {
        await buildChat();
        const input = q<HTMLInputElement>('composer-chat-file-input')!;
        expect(input.tabIndex).toBe(-1);
        expect(input.getAttribute('accept')).toBe('.pdf,.txt');
        expect(input.getAttribute('aria-label')).toBe('Choose a file to add to this chat');
        let opened = 0;
        input.click = () => {
          opened++;
        };
        q<HTMLButtonElement>('composer-more')!.click();
        await render();
        q<HTMLButtonElement>('composer-add-to-chat')!.click();
        expect(opened).toBe(1);

        const file = new File(['x'], 'notes.txt');
        Object.defineProperty(input, 'files', { configurable: true, value: [file] });
        input.dispatchEvent(new Event('change'));
        expect(toChat).toEqual([file]);
        expect(attached).toEqual([]);
      });

      it('says while dragging that the file is kept with the chat until it is deleted', async () => {
        await buildChat();
        const enter = new Event('dragenter', { bubbles: true, cancelable: true });
        Object.defineProperty(enter, 'dataTransfer', { value: { types: ['Files'] } });
        root().querySelector('form.composer')!.dispatchEvent(enter);
        await render();
        expect(root().querySelector('.drop-overlay')?.textContent?.trim()).toBe(
          'Drop a file to keep it with this chat until the chat is deleted',
        );
      });

      it('takes a dropped file, also without the document tools', async () => {
        await buildChat({ attachEnabled: false });
        const file = new File(['%PDF'], 'a.pdf', { type: 'application/pdf' });
        drop(file);
        expect(toChat).toEqual([file]);
        expect(attached).toEqual([]);
      });

      it('is never offered in an incognito chat, which keeps its own menu and drop', async () => {
        await buildChat({ incognito: true, attachEnabled: false, projectUpload: true });
        expect(q('composer-add-to-chat')).toBeNull();
        expect(q('composer-chat-file-input')).toBeNull();
        expect(menuTexts()).toEqual([
          'Add to this incognito chat | Deleted from Polder when you leave',
        ]);
        drop(new File(['%PDF'], 'a.pdf', { type: 'application/pdf' }));
        expect(toChat).toEqual([]);
        expect(attached).toEqual([]);
      });

      it('leaves the analyze-only menu, with the new label, when chat files are off', async () => {
        await build();
        expect(q('composer-add-to-chat')).toBeNull();
        expect(q('composer-attach')!.textContent?.trim()).toBe('Analyze a PDF (not saved)');
      });
    });
  });

  describe('send', () => {
    it('is disabled while the box is empty and names itself', async () => {
      await build();
      const send = q<HTMLButtonElement>('composer-send')!;
      expect(send.disabled).toBe(true);
      expect(send.type).toBe('button');
      expect(send.getAttribute('aria-label')).toBe('Send question');
      expect(send.getAttribute('title')).toBe('Send question');
    });

    it('emits the trimmed text on click and clears the box', async () => {
      await build();
      await type('  How do I request leave?  ');
      const send = q<HTMLButtonElement>('composer-send')!;
      expect(send.disabled).toBe(false);

      send.click();
      await render();

      expect(sent).toEqual(['How do I request leave?']);
      expect(textarea().value).toBe('');
    });

    it('stays disabled while the composer is disabled', async () => {
      await build({ disabled: true });
      await type('Question');
      expect(q<HTMLButtonElement>('composer-send')!.disabled).toBe(true);
    });
  });

  describe('stop', () => {
    it('turns the same button into Stop, enabled with an empty box', async () => {
      await build();
      const send = q<HTMLButtonElement>('composer-send')!;

      fixture.componentRef.setInput('streaming', true);
      await render();

      const stop = q<HTMLButtonElement>('composer-stop')!;
      expect(stop).toBe(send);
      expect(q('composer-send')).toBeNull();
      expect(stop.disabled).toBe(false);
      expect(stop.getAttribute('aria-label')).toBe('Stop answer');
      expect(stop.getAttribute('title')).toBe('Stop answer');
    });

    it('emits stopAnswer (not submitQuestion) and focuses the textarea', async () => {
      await build({ streaming: true });
      await type('Next question');

      q<HTMLButtonElement>('composer-stop')!.click();

      expect(stops).toBe(1);
      expect(sent).toEqual([]);
      expect(document.activeElement).toBe(textarea());
    });

    it('moves focus from the button to the textarea when the answer ends', async () => {
      await build({ streaming: true });
      q<HTMLButtonElement>('composer-stop')!.focus();
      expect(document.activeElement).toBe(q('composer-stop'));

      fixture.componentRef.setInput('streaming', false);
      await render();

      expect(document.activeElement).toBe(textarea());
    });

    it('leaves focus alone when the answer ends elsewhere', async () => {
      await build({ streaming: true });
      const more = q<HTMLButtonElement>('composer-more')!;
      more.focus();

      fixture.componentRef.setInput('streaming', false);
      await render();

      expect(document.activeElement).toBe(more);
    });

    it('keeps the menu usable while streaming', async () => {
      await build({ streaming: true });
      expect(q<HTMLButtonElement>('composer-more')!.disabled).toBe(false);
    });
  });

  describe('keyboard', () => {
    it('does not submit on Enter while an input method composes', async () => {
      await build();
      await type('日本語');
      const event = pressEnter({ isComposing: true });
      expect(sent).toEqual([]);
      expect(event.defaultPrevented).toBe(false);
    });

    it('does not submit on Enter with keyCode 229', async () => {
      await build();
      await type('Question');
      const event = new KeyboardEvent('keydown', { key: 'Enter', cancelable: true });
      Object.defineProperty(event, 'keyCode', { value: 229 });
      textarea().dispatchEvent(event);
      expect(sent).toEqual([]);
    });

    it('ignores Enter while streaming and keeps the text', async () => {
      await build({ streaming: true });
      await type('Next question');
      pressEnter();
      await render();
      expect(sent).toEqual([]);
      expect(textarea().value).toBe('Next question');
    });

    it('does not submit on Shift+Enter', async () => {
      await build();
      await type('First line');
      const event = pressEnter({ shiftKey: true });
      expect(sent).toEqual([]);
      expect(event.defaultPrevented).toBe(false);
    });

    it('submits on a plain Enter', async () => {
      await build();
      await type('Question');
      pressEnter();
      expect(sent).toEqual(['Question']);
    });
  });
});
