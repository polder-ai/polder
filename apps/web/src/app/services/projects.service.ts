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
 */

import { HttpClient, HttpErrorResponse, HttpParams } from '@angular/common/http';
import { Service, inject, signal } from '@angular/core';
import { type Observable, type OperatorFunction, catchError, tap, throwError } from 'rxjs';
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

@Service()
export class ProjectsService {
  private readonly http = inject(HttpClient);
  private readonly baseUrl = environment.apiBaseUrl;
  private readonly reportAccessDenied = injectReportAccessDenied();

  private readonly _projects = signal<Project[]>([]);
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
        { params },
      )
      .pipe(
        this.policyErrors<UploadProjectDocumentResponse>(),
        tap((res) => this.store(res.project)),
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

  /** Puts `project` in the list (replacing its older copy) and re-sorts. */
  private store(project: Project): void {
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
