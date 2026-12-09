/**
 * One project upload, as the project page and the chat composer both need it:
 * the call (ProjectsService.uploadWithProgress) with its outcome sorted into
 * steps, so neither place reads HTTP errors itself.
 *
 * Steps: `progress` while the file is sent; then exactly one of
 *   - `done`: the answer (`outcome` added, replaced or duplicate), with the
 *     number of old documents a replace could not delete (`notReplaced`);
 *   - `conflict`: 409 `project_document_name_conflict`, with the ids of the
 *     documents that carry the name; send the file again with `replace` and
 *     those ids, or with `keep` (#314);
 *   - `failed`: any other refusal or error, as the text to show.
 * The stream never errors.
 */

import { HttpErrorResponse } from '@angular/common/http';
import { Service, inject } from '@angular/core';
import {
  type ProjectNameConflictChoice,
  type UploadProjectDocumentResponse,
  isProjectDocumentNameConflictBody,
} from '@polder-ai/shared-types';
import { type Observable, catchError, filter, firstValueFrom, map, of } from 'rxjs';

import { bodyCode } from '../i18n/error-texts';
import { type I18nText } from '../i18n/i18n-text';
import { ProjectsService } from './projects.service';
import { projectErrorText } from './projects.util';

export type ProjectUploadResult =
  | { kind: 'done'; response: UploadProjectDocumentResponse; notReplaced: number }
  | { kind: 'conflict'; conflictIds: string[] }
  | { kind: 'failed'; reason: I18nText };

export type ProjectUploadStep = { kind: 'progress'; percent: number | null } | ProjectUploadResult;

@Service()
export class ProjectUploadService {
  private readonly projects = inject(ProjectsService);

  /** Sends `file` to project `id`; see the file comment for the steps. */
  send(
    id: string,
    file: File,
    choice?: ProjectNameConflictChoice,
    replaceIds: readonly string[] = [],
  ): Observable<ProjectUploadStep> {
    return this.projects.uploadWithProgress(id, file, choice, replaceIds).pipe(
      map((event): ProjectUploadStep =>
        event.type === 'progress'
          ? { kind: 'progress', percent: event.percent }
          : {
              kind: 'done',
              response: event.response,
              notReplaced: event.response.notReplacedDocumentIds?.length ?? 0,
            },
      ),
      catchError((err: unknown) => of(failureStep(err))),
    );
  }

  /** Like {@link send}, but waits for the result and skips the progress. */
  sendAndWait(
    id: string,
    file: File,
    choice?: ProjectNameConflictChoice,
    replaceIds: readonly string[] = [],
  ): Promise<ProjectUploadResult> {
    return firstValueFrom(
      this.send(id, file, choice, replaceIds).pipe(
        filter((step): step is ProjectUploadResult => step.kind !== 'progress'),
      ),
    );
  }
}

function failureStep(err: unknown): ProjectUploadResult {
  if (
    err instanceof HttpErrorResponse &&
    bodyCode(err.error) === 'project_document_name_conflict'
  ) {
    const conflictIds = isProjectDocumentNameConflictBody(err.error)
      ? (err.error.conflictingDocumentIds ?? [])
      : [];
    return { kind: 'conflict', conflictIds };
  }
  return { kind: 'failed', reason: projectErrorText(err) };
}
