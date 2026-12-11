/**
 * Web client for Projects (private, user-uploaded document collections).
 *
 * Talks to the NestJS gateway under `/api/projects/**` through HttpClient
 * (the API interceptor adds the request id, the user id and the cookies).
 * The routes are gated by the `documents` feature: a refused call answers
 * 403 with an AccessDeniedBody; like {@link ApiService}, it is reported
 * (ACCESS_DENIALS, so the capabilities load again and the entry goes) and
 * thrown as a typed {@link AccessDeniedError}. Any other failure stays an
 * HttpErrorResponse whose `code` (ApiErrorBody) picks the text
 * (`projectErrorText`).
 *
 * The service also holds the user's project list, which the projects page and
 * the chat's project picker share: every call that changes a project updates
 * it, newest change first.
 *
 * The files of a chat (#413) live in a hidden project bound to that chat's
 * thread (`conversation`, `conversationDetail`). Such a project never enters
 * the list, also not through an upload or a delete in it: the picker and the
 * projects page do not show it.
 */

import {
  HttpClient,
  HttpErrorResponse,
  type HttpEvent,
  HttpEventType,
  HttpParams,
} from '@angular/common/http';
import { Service, inject, signal } from '@angular/core';
import {
  EMPTY,
  type Observable,
  type OperatorFunction,
  catchError,
  filter,
  map,
  mergeMap,
  of,
  tap,
  throwError,
} from 'rxjs';
import {
  type CreateProjectRequest,
  type CreateProjectResponse,
  type DeleteProjectDocumentResponse,
  type DeleteProjectResponse,
  type ListProjectsResponse,
  PROJECT_NAME_CONFLICT_PARAM,
  PROJECT_REPLACE_IDS_PARAM,
  PROJECT_UPLOAD_FIELD,
  type Project,
  type ProjectDetailResponse,
  type ProjectNameConflictChoice,
  type RenameProjectRequest,
  type RenameProjectResponse,
  type UploadProjectDocumentResponse,
} from '@polder-ai/shared-types';

import { environment } from '../../environments/environment';
import { AccessDeniedError, accessDeniedBody, injectReportAccessDenied } from './access.util';

/** The answer of an upload. */
export interface ProjectUploadDone {
  type: 'done';
  response: UploadProjectDocumentResponse;
}

/** What an upload reports while it runs: the sending progress, then the answer. */
export type ProjectUploadEvent = { type: 'progress'; percent: number | null } | ProjectUploadDone;

@Service()
export class ProjectsService {
  private readonly http = inject(HttpClient);
  private readonly baseUrl = environment.apiBaseUrl;
  private readonly reportAccessDenied = injectReportAccessDenied();

  private readonly _projects = signal<Project[]>([]);
  /** Ids of the chats' own projects (#413), which stay out of the list. */
  private readonly hiddenIds = new Set<string>();
  /** True once a list load has succeeded. */
  private readonly _loaded = signal<boolean>(false);

  /** The user's projects, most recently updated first (as of the last call). */
  readonly projects = this._projects.asReadonly();
  readonly loaded = this._loaded.asReadonly();

  /** Loads the project list into {@link projects}. */
  list(): Observable<ListProjectsResponse> {
    return this.http.get<ListProjectsResponse>(`${this.baseUrl}/api/projects`).pipe(
      this.policyErrors<ListProjectsResponse>(),
      tap((res) => {
        this._projects.set(sortProjects(res.projects ?? []));
        this._loaded.set(true);
      }),
    );
  }

  create(name: string): Observable<CreateProjectResponse> {
    const body: CreateProjectRequest = { name };
    return this.http.post<CreateProjectResponse>(`${this.baseUrl}/api/projects`, body).pipe(
      this.policyErrors<CreateProjectResponse>(),
      tap((res) => this.store(res.project)),
    );
  }

  /**
   * The caller's personal inbox (ADR 0020), found or created by the gateway (201 created, 200
   * existing); stored in the list like any project.
   */
  inbox(): Observable<CreateProjectResponse> {
    return this.http.post<CreateProjectResponse>(`${this.baseUrl}/api/projects/inbox`, null).pipe(
      this.policyErrors<CreateProjectResponse>(),
      tap((res) => this.store(res.project)),
    );
  }

  /**
   * The own project of chat `threadId` (#413), found or created by the gateway (201 created,
   * 200 existing). Its documents go through `uploadWithProgress` like any project's.
   */
  conversation(threadId: string): Observable<CreateProjectResponse> {
    return this.http.post<CreateProjectResponse>(this.conversationUrl(threadId), null).pipe(
      this.policyErrors<CreateProjectResponse>(),
      tap((res) => this.hide(res.project.id)),
    );
  }

  /**
   * The own project of chat `threadId` with its documents (#413). Fails with 404
   * `project_not_found` while the chat has no files.
   */
  conversationDetail(threadId: string): Observable<ProjectDetailResponse> {
    return this.http.get<ProjectDetailResponse>(this.conversationUrl(threadId)).pipe(
      this.policyErrors<ProjectDetailResponse>(),
      tap((res) => this.hide(res.project.id)),
    );
  }

  /** The project with its documents and their live status. Refreshes the project in the list. */
  detail(id: string): Observable<ProjectDetailResponse> {
    return this.http.get<ProjectDetailResponse>(`${this.baseUrl}/api/projects/${seg(id)}`).pipe(
      this.policyErrors<ProjectDetailResponse>(),
      tap((res) => this.storeIfKnown(res.project)),
    );
  }

  rename(id: string, name: string): Observable<RenameProjectResponse> {
    const body: RenameProjectRequest = { name };
    return this.http
      .patch<RenameProjectResponse>(`${this.baseUrl}/api/projects/${seg(id)}`, body)
      .pipe(
        this.policyErrors<RenameProjectResponse>(),
        tap((res) => this.store(res.project)),
      );
  }

  remove(id: string): Observable<DeleteProjectResponse> {
    return this.http.delete<DeleteProjectResponse>(`${this.baseUrl}/api/projects/${seg(id)}`).pipe(
      this.policyErrors<DeleteProjectResponse>(),
      tap(() => this._projects.update((all) => all.filter((p) => p.id !== id))),
    );
  }

  /**
   * Uploads one file (multipart, field PROJECT_UPLOAD_FIELD); the answer is 202, parsing
   * continues in the background, or 200 with outcome `duplicate` when the project already
   * holds this content. Without `onNameConflict` the gateway asks: a name the project already
   * holds with other content fails with 409 `project_document_name_conflict` (with the ids of
   * those documents); send the upload again with `replace` and the ids the user agreed to
   * replace (`replaceIds`, only with `replace`), or with `keep`.
   */
  upload(
    id: string,
    file: File,
    onNameConflict?: ProjectNameConflictChoice,
    replaceIds: readonly string[] = [],
  ): Observable<UploadProjectDocumentResponse> {
    return this.uploadWithProgress(id, file, onNameConflict, replaceIds).pipe(
      filter((event): event is ProjectUploadDone => event.type === 'done'),
      map((event) => event.response),
    );
  }

  /**
   * Like {@link upload}, but emits a `progress` event while the file is sent (the share of the
   * bytes that left, 0 to 100, or null when the browser does not know the total) and then
   * one `done` event with the answer.
   */
  uploadWithProgress(
    id: string,
    file: File,
    onNameConflict?: ProjectNameConflictChoice,
    replaceIds: readonly string[] = [],
  ): Observable<ProjectUploadEvent> {
    const form = new FormData();
    form.append(PROJECT_UPLOAD_FIELD, file, file.name);
    let params: HttpParams | undefined;
    if (onNameConflict) {
      params = new HttpParams().set(PROJECT_NAME_CONFLICT_PARAM, onNameConflict);
      if (onNameConflict === 'replace' && replaceIds.length > 0) {
        params = params.set(PROJECT_REPLACE_IDS_PARAM, replaceIds.join(','));
      }
    }
    // No Content-Type: the browser sets the multipart boundary itself.
    return this.http
      .post<UploadProjectDocumentResponse>(
        `${this.baseUrl}/api/projects/${seg(id)}/documents`,
        form,
        { params, observe: 'events', reportProgress: true },
      )
      .pipe(
        this.policyErrors<HttpEvent<UploadProjectDocumentResponse>>(),
        mergeMap((event): Observable<ProjectUploadEvent> => {
          if (event.type === HttpEventType.UploadProgress) {
            const percent = event.total
              ? Math.min(100, Math.round((event.loaded / event.total) * 100))
              : null;
            return of({ type: 'progress', percent });
          }
          if (event.type === HttpEventType.Response) {
            // A 2xx without a body is not an answer: end in an error (shown as a failure)
            // rather than complete without `done`, which would leave the caller waiting.
            return event.body
              ? of({ type: 'done', response: event.body })
              : throwError(() => new Error('The upload answer has no body.'));
          }
          return EMPTY;
        }),
        tap((event) => {
          if (event.type === 'done') {
            this.store(event.response.project);
          }
        }),
      );
  }

  removeDocument(id: string, documentId: string): Observable<DeleteProjectDocumentResponse> {
    return this.http
      .delete<DeleteProjectDocumentResponse>(
        `${this.baseUrl}/api/projects/${seg(id)}/documents/${seg(documentId)}`,
      )
      .pipe(
        this.policyErrors<DeleteProjectDocumentResponse>(),
        tap((res) => this.store(res.project)),
      );
  }

  private conversationUrl(threadId: string): string {
    return `${this.baseUrl}/api/projects/conversations/${seg(threadId)}`;
  }

  /** Keeps a chat's own project out of the list from now on. */
  private hide(id: string): void {
    this.hiddenIds.add(id);
    if (this._projects().some((p) => p.id === id)) {
      this._projects.update((all) => all.filter((p) => p.id !== id));
    }
  }

  /** Puts `project` in the list (replacing its older copy) and re-sorts; never a chat's own. */
  private store(project: Project): void {
    if (this.hiddenIds.has(project.id)) {
      return;
    }
    this._projects.update((all) =>
      sortProjects([project, ...all.filter((p) => p.id !== project.id)]),
    );
  }

  private storeIfKnown(project: Project): void {
    if (this._projects().some((p) => p.id === project.id)) {
      this.store(project);
    }
  }

  /** A policy 403 becomes a reported {@link AccessDeniedError}; anything else passes through. */
  private policyErrors<T>(): OperatorFunction<T, T> {
    return catchError((err: unknown) => {
      const denied =
        err instanceof HttpErrorResponse && err.status === 403 ? accessDeniedBody(err.error) : null;
      if (!denied) {
        return throwError(() => err);
      }
      this.reportAccessDenied(denied);
      return throwError(() => new AccessDeniedError(denied));
    });
  }
}

function seg(id: string): string {
  return encodeURIComponent(id);
}

function sortProjects(projects: Project[]): Project[] {
  return [...projects].sort((a, b) => b.updatedAt - a.updatedAt);
}
