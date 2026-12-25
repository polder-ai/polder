/**
 * Behaviour spec for the projects list page (`/projects`) on
 * HttpTestingController: it lists the user's projects with their counts and a
 * link to each, creates one (trimmed name, new row first), renames inline
 * (Enter saves, Escape cancels, a refusal keeps the field), and deletes after
 * a confirmation that names the project and its documents. Every refusal
 * shows the text of the gateway's error code. Texts in English.
 */

import { provideHttpClient } from '@angular/common/http';
import { HttpTestingController, provideHttpClientTesting } from '@angular/common/http/testing';
import { provideZonelessChangeDetection } from '@angular/core';
import { type ComponentFixture, TestBed } from '@angular/core/testing';
import { provideRouter } from '@angular/router';
import type { Project } from '@polder-ai/shared-types';

import { environment } from '../../../environments/environment';
import { ProjectsListPageComponent } from './projects-list.component';

const BASE = `${environment.apiBaseUrl}/api/projects`;
const P1 = '3f2b1c4e-5d6a-4b7c-8d9e-0a1b2c3d4e5f';
const P2 = '9a8b7c6d-5e4f-4a3b-8c2d-1e0f9a8b7c6d';

function project(id: string, name: string, over: Partial<Project> = {}): Project {
  return {
    id,
    name,
    createdAt: 1_700_000_000_000,
    updatedAt: 1_700_000_000_000,
    documentCount: 3,
    totalBytes: 5 * 1024 * 1024,
    ...over,
  };
}

describe('ProjectsListPageComponent', () => {
  let fixture: ComponentFixture<ProjectsListPageComponent>;
  let http: HttpTestingController;
  let root: HTMLElement;

  async function settle(): Promise<void> {
    await fixture.whenStable();
    fixture.detectChanges();
    await fixture.whenStable();
  }

  async function open(projects: Project[] = [project(P1, 'Contracts'), project(P2, 'HR files')]) {
    TestBed.configureTestingModule({
      providers: [
        provideZonelessChangeDetection(),
        provideHttpClient(),
        provideHttpClientTesting(),
        provideRouter([]),
      ],
    });
    http = TestBed.inject(HttpTestingController);
    fixture = TestBed.createComponent(ProjectsListPageComponent);
    root = fixture.nativeElement as HTMLElement;
    fixture.detectChanges();
    http.expectOne(BASE).flush({ projects });
    await settle();
  }

  function q<T extends HTMLElement>(selector: string, within: ParentNode = root): T {
    const el = within.querySelector<T>(selector);
    if (!el) {
      throw new Error(`nothing matches ${selector}`);
    }
    return el;
  }

  function row(id: string): HTMLElement {
    return q(`[data-testid="project-row-${id}"]`);
  }

  function type(input: HTMLInputElement, value: string): void {
    input.value = value;
    input.dispatchEvent(new Event('input'));
  }

  afterEach(() => {
    http.verify();
    fixture.destroy();
  });

  it('lists the projects with a link, the document count, the size and the last change', async () => {
    await open();
    const first = row(P1);
    const link = q<HTMLAnchorElement>('[data-testid="project-open"]', first);
    expect(link.textContent?.trim()).toBe('Contracts');
    expect(link.getAttribute('href')).toBe(`/projects/${P1}`);
    expect(link.getAttribute('aria-label')).toBe('Open project Contracts');
    expect(first.textContent).toContain('Documents: 3');
    expect(first.textContent).toContain('Size: 5.0 MB');
    expect(first.textContent).toContain('Updated');
    expect(root.querySelectorAll('.rows > li').length).toBe(2);
    expect(root.querySelector('[data-testid="projects-empty"]')).toBeNull();
  });

  it('shows the personal inbox by its localized name, without a rename (ADR 0020)', async () => {
    await open([project(P1, 'Inbox', { inbox: true }), project(P2, 'HR files')]);
    const inbox = row(P1);
    expect(q('[data-testid="project-open"]', inbox).textContent?.trim()).toBe('My inbox');
    expect(inbox.querySelector('[data-testid="project-rename"]')).toBeNull();
    expect(inbox.querySelector('[data-testid="project-delete"]')).not.toBeNull();
    expect(row(P2).querySelector('[data-testid="project-rename"]')).not.toBeNull();
  });

  it('names the inbox, not its stored name, in the labels a screen reader reads (#404)', async () => {
    await open([project(P1, 'Inbox', { inbox: true }), project(P2, 'HR files')]);
    const inbox = row(P1);
    expect(q('[data-testid="project-open"]', inbox).getAttribute('aria-label')).toBe(
      'Open my inbox',
    );
    expect(q('[data-testid="project-delete"]', inbox).getAttribute('aria-label')).toBe(
      'Delete my inbox',
    );
    expect(q('[data-testid="project-open"]', row(P2)).getAttribute('aria-label')).toBe(
      'Open project HR files',
    );
    q<HTMLButtonElement>('[data-testid="project-delete"]', inbox).click();
    await settle();
    expect(root.querySelector('.dialog:not(.dialog-leave) .message')?.textContent).toContain(
      'Your inbox and its documents',
    );
  });

  it('says so when there are no projects yet', async () => {
    await open([]);
    expect(q('[data-testid="projects-empty"]').textContent).toContain('You have no projects yet');
    expect(root.querySelector('.rows')).toBeNull();
  });

  it('shows a failed load as an alert with the reason, and loads again on retry', async () => {
    TestBed.configureTestingModule({
      providers: [
        provideZonelessChangeDetection(),
        provideHttpClient(),
        provideHttpClientTesting(),
        provideRouter([]),
      ],
    });
    http = TestBed.inject(HttpTestingController);
    fixture = TestBed.createComponent(ProjectsListPageComponent);
    root = fixture.nativeElement as HTMLElement;
    fixture.detectChanges();
    http
      .expectOne(BASE)
      .flush(
        { statusCode: 503, code: 'project_agent_unavailable', message: 'down' },
        { status: 503, statusText: 'Unavailable' },
      );
    await settle();
    const alert = q('[data-testid="projects-error"]');
    expect(alert.getAttribute('role')).toBe('alert');
    expect(alert.textContent).toContain('document service for projects cannot be reached');
    expect(root.querySelector('[data-testid="projects-empty"]')).toBeNull();

    q<HTMLButtonElement>('[data-testid="projects-retry"]').click();
    http.expectOne(BASE).flush({ projects: [project(P1, 'Contracts')] });
    await settle();
    expect(root.querySelector('[data-testid="projects-error"]')).toBeNull();
    expect(root.querySelectorAll('.rows > li').length).toBe(1);
  });

  describe('create', () => {
    it('keeps the button off until there is a name, then sends it trimmed', async () => {
      await open([]);
      const submit = q<HTMLButtonElement>('[data-testid="project-create-submit"]');
      const field = q<HTMLInputElement>('[data-testid="project-create-name"]');
      expect(submit.disabled).toBe(true);
      type(field, '   ');
      await settle();
      expect(submit.disabled).toBe(true);

      type(field, '  Contracts 2026  ');
      await settle();
      expect(submit.disabled).toBe(false);
      submit.click();
      await settle();
      const req = http.expectOne(BASE);
      expect(req.request.method).toBe('POST');
      expect(req.request.body).toEqual({ name: 'Contracts 2026' });
      req.flush({ project: project(P1, 'Contracts 2026', { documentCount: 0, totalBytes: 0 }) });
      await settle();

      expect(row(P1).textContent).toContain('Contracts 2026');
      expect(field.value).toBe('');
      expect(root.querySelector('[data-testid="projects-empty"]')).toBeNull();
    });

    it('limits the name to the contract length', async () => {
      await open([]);
      expect(q<HTMLInputElement>('[data-testid="project-create-name"]').maxLength).toBe(80);
    });

    it('shows the reason of a refusal and keeps what was typed', async () => {
      await open([]);
      const field = q<HTMLInputElement>('[data-testid="project-create-name"]');
      type(field, 'Another');
      await settle();
      q<HTMLButtonElement>('[data-testid="project-create-submit"]').click();
      await settle();
      http
        .expectOne(BASE)
        .flush(
          { statusCode: 409, code: 'project_limit_reached', message: 'x' },
          { status: 409, statusText: 'Conflict' },
        );
      await settle();
      expect(q('[data-testid="projects-error"]').textContent).toContain(
        'maximum number of projects',
      );
      expect(field.value).toBe('Another');
      expect(root.querySelector('[data-testid="projects-retry"]')).toBeNull();
    });
  });

  describe('rename', () => {
    async function startRename(id: string, name: string): Promise<HTMLInputElement> {
      q<HTMLButtonElement>('[data-testid="project-rename"]', row(id)).click();
      await settle();
      const field = q<HTMLInputElement>('[data-testid="project-rename-input"]', row(id));
      expect(field.value).toBe(name);
      return field;
    }

    it('edits in place, focuses the field and saves on submit', async () => {
      await open();
      const field = await startRename(P1, 'Contracts');
      expect(document.activeElement).toBe(field);
      type(field, 'Contracts 2026');
      await settle();
      q<HTMLButtonElement>('[data-testid="project-rename-save"]', row(P1)).click();
      await settle();
      const req = http.expectOne(`${BASE}/${P1}`);
      expect(req.request.method).toBe('PATCH');
      expect(req.request.body).toEqual({ name: 'Contracts 2026' });
      req.flush({ project: project(P1, 'Contracts 2026', { updatedAt: 1_800_000_000_000 }) });
      await settle();

      expect(row(P1).querySelector('[data-testid="project-rename-input"]')).toBeNull();
      expect(q('[data-testid="project-open"]', row(P1)).textContent?.trim()).toBe('Contracts 2026');
      // The changed project moves to the top, and focus returns to its Rename button.
      expect(root.querySelector('.rows > li')?.getAttribute('data-testid')).toBe(
        `project-row-${P1}`,
      );
      expect(document.activeElement).toBe(q('[data-testid="project-rename"]', row(P1)));
    });

    it('cancels with Escape without a request, and leaves the name alone', async () => {
      await open();
      const field = await startRename(P1, 'Contracts');
      type(field, 'Something else');
      field.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
      await settle();
      http.expectNone(`${BASE}/${P1}`);
      expect(q('[data-testid="project-open"]', row(P1)).textContent?.trim()).toBe('Contracts');
    });

    it('does not call the gateway for an unchanged name', async () => {
      await open();
      await startRename(P1, 'Contracts');
      q<HTMLButtonElement>('[data-testid="project-rename-save"]', row(P1)).click();
      await settle();
      http.expectNone(`${BASE}/${P1}`);
      expect(row(P1).querySelector('[data-testid="project-rename-input"]')).toBeNull();
    });

    it('keeps the field and says why when the gateway refuses the name', async () => {
      await open();
      const field = await startRename(P1, 'Contracts');
      type(field, 'x');
      await settle();
      q<HTMLButtonElement>('[data-testid="project-rename-save"]', row(P1)).click();
      await settle();
      http
        .expectOne(`${BASE}/${P1}`)
        .flush(
          { statusCode: 400, code: 'project_name_invalid', message: 'bad' },
          { status: 400, statusText: 'Bad Request' },
        );
      await settle();
      expect(q('[data-testid="projects-error"]').textContent).toContain(
        'project name is empty, too long',
      );
      expect(q<HTMLInputElement>('[data-testid="project-rename-input"]', row(P1)).value).toBe('x');
    });
  });

  describe('delete', () => {
    function dialog(): HTMLElement | null {
      return root.querySelector('.dialog:not(.dialog-leave)');
    }

    it('asks first, naming the project and its documents, and sends nothing on cancel', async () => {
      await open();
      q<HTMLButtonElement>('[data-testid="project-delete"]', row(P1)).click();
      await settle();
      const confirm = dialog();
      expect(confirm?.querySelector('.title')?.textContent?.trim()).toBe('Delete this project?');
      expect(confirm?.querySelector('.message')?.textContent).toContain(
        'The project “Contracts” and its documents (3) are removed for good.',
      );

      q<HTMLButtonElement>('.btn-cancel', confirm!).click();
      await settle();
      http.expectNone(`${BASE}/${P1}`);
      expect(root.querySelectorAll('.rows > li').length).toBe(2);
    });

    it('deletes after the confirmation and takes the row away', async () => {
      await open();
      q<HTMLButtonElement>('[data-testid="project-delete"]', row(P1)).click();
      await settle();
      expect(
        q<HTMLButtonElement>('[data-testid="project-delete"]', row(P1)).getAttribute('aria-label'),
      ).toBe('Delete project Contracts');
      q<HTMLButtonElement>('.btn-confirm', dialog()!).click();
      await settle();
      const req = http.expectOne(`${BASE}/${P1}`);
      expect(req.request.method).toBe('DELETE');
      req.flush({ id: P1, deletedDocuments: 3 });
      await settle();
      expect(root.querySelector(`[data-testid="project-row-${P1}"]`)).toBeNull();
      expect(root.querySelectorAll('.rows > li').length).toBe(1);
    });

    it('keeps the row and says why when the delete fails', async () => {
      await open();
      q<HTMLButtonElement>('[data-testid="project-delete"]', row(P1)).click();
      await settle();
      q<HTMLButtonElement>('.btn-confirm', dialog()!).click();
      await settle();
      http
        .expectOne(`${BASE}/${P1}`)
        .flush(
          { statusCode: 503, code: 'project_agent_unavailable', message: 'down' },
          { status: 503, statusText: 'Unavailable' },
        );
      await settle();
      expect(q('[data-testid="projects-error"]').textContent).toContain('Nothing was changed');
      expect(root.querySelector(`[data-testid="project-row-${P1}"]`)).not.toBeNull();
    });
  });
});
