/**
 * The errors of /api/projects: ApiErrorBody objects with a `project_*` code (shared-types), so
 * the web app shows its own text, and the mapping of the agent client's errors onto them.
 */

import { HttpException, HttpStatus, InternalServerErrorException, Logger } from '@nestjs/common';
import type {
  ApiErrorBody,
  ApiErrorCode,
  ProjectDocumentNameConflictBody,
} from '@polder-ai/shared-types';

import { errorSummary } from '../media/error-summary';

import {
  ProjectsAgentHttpError,
  ProjectsAgentResponseError,
  ProjectsAgentUnavailableError,
} from './projects.client';

/** An HttpException whose body is exactly the ApiErrorBody. */
export function projectError(
  status: number,
  code: ApiErrorCode,
  message: string,
  field?: string,
): HttpException {
  const body: ApiErrorBody = {
    statusCode: status,
    code,
    message,
    ...(field !== undefined ? { field } : {}),
  };
  return new HttpException(body, status);
}

export const projectsDisabled = (): HttpException =>
  projectError(404, 'projects_disabled', 'Projects are turned off.');

export const projectNotFound = (): HttpException =>
  projectError(404, 'project_not_found', 'Project not found.');

export const projectDocumentNotFound = (): HttpException =>
  projectError(404, 'project_document_not_found', 'Document not found.');

/**
 * 409 `project_document_name_conflict` with the ids of the project's documents that have the
 * upload's name and other content (ProjectDocumentNameConflictBody). The caller owns the
 * project, so the ids are its own.
 */
export const projectDocumentNameConflict = (conflictingDocumentIds: string[]): HttpException => {
  const body: ProjectDocumentNameConflictBody = {
    statusCode: 409,
    code: 'project_document_name_conflict',
    message:
      'The project already holds a document with this name and different content. Upload again with onNameConflict=replace (and replaceIds) or onNameConflict=keep.',
    field: 'onNameConflict',
    conflictingDocumentIds,
  };
  return new HttpException(body, 409);
};

export const projectAgentUnavailable = (): HttpException =>
  projectError(
    503,
    'project_agent_unavailable',
    'Projects are temporarily unavailable: the document agent cannot be reached.',
  );

export const projectFileTooLarge = (maxFileSizeMb?: number): HttpException =>
  projectError(
    413,
    'project_file_too_large',
    maxFileSizeMb === undefined
      ? 'The file is larger than allowed.'
      : `The file is larger than the allowed ${maxFileSizeMb} MB.`,
  );

export const projectTypeNotAllowed = (): HttpException =>
  projectError(415, 'project_type_not_allowed', 'This file type is not allowed.');

export const projectContentMismatch = (): HttpException =>
  projectError(415, 'project_content_mismatch', 'The file content does not match its type.');

const logger = new Logger('Projects');

/**
 * The HTTP error for a failed agent call: unreachable (or no token) → 503
 * `project_agent_unavailable`; the agent's own size and type refusals → their `project_*`
 * code; any other agent answer → 502 `project_agent_error`. An HttpException passes through.
 * Anything else is a generic 500 that never echoes the error (its message can name paths or
 * hosts); a summary goes to the log.
 */
export function mapAgentError(err: unknown): HttpException {
  if (err instanceof HttpException) return err;
  if (err instanceof ProjectsAgentUnavailableError) return projectAgentUnavailable();
  if (err instanceof ProjectsAgentHttpError) {
    if (err.status === 413 && err.detail === 'too_large') return projectFileTooLarge();
    if (err.status === 415 && err.detail === 'type_not_allowed') return projectTypeNotAllowed();
    if (err.status === 415 && err.detail === 'content_mismatch') return projectContentMismatch();
  } else if (!(err instanceof ProjectsAgentResponseError)) {
    logger.error(`project request failed unexpectedly: ${errorSummary(err)}`);
    return new InternalServerErrorException('The project request failed unexpectedly.');
  }
  return projectError(
    HttpStatus.BAD_GATEWAY,
    'project_agent_error',
    'The document agent failed or answered unexpectedly.',
  );
}
