/**
 * The errors of /api/uploads (ADR 0020): ApiErrorBody objects with an `upload_*` code, so the
 * web app shows its own text. The file checks reuse the `project_*` codes (projects.errors.ts).
 */

import type { HttpException } from '@nestjs/common';

import { projectError } from '../projects/projects.errors';

export const uploadNotFound = (): HttpException =>
  projectError(404, 'upload_not_found', 'Upload not found.');

export const uploadTargetForbidden = (): HttpException =>
  projectError(
    403,
    'upload_target_forbidden',
    'Only administrators can add files to the shared documents folder.',
  );

export const uploadTargetUnavailable = (): HttpException =>
  projectError(
    503,
    'upload_target_unavailable',
    'The shared documents folder cannot take files right now.',
  );

/**
 * The documents folder is on a network share, which the filesystem agent refuses by design
 * (agent 409 `remote_root`, #251): permanent, so 409 and not the 503 of a folder that cannot take
 * files for now (#424).
 */
export const uploadTargetNetworkShare = (): HttpException =>
  projectError(
    409,
    'upload_target_network_share',
    'The shared documents folder is on a network share, so files are not added to it from here. ' +
      'Copy the file into that folder yourself, or add it to a chat or a project.',
  );

export const uploadFileTooSmall = (): HttpException =>
  projectError(
    422,
    'upload_file_too_small',
    'The file is too small to be indexed, so it was not added to the shared documents folder.',
  );

export const uploadChanged = (): HttpException =>
  projectError(
    409,
    'upload_changed',
    'The file in the shared documents folder was changed since the upload, so it was not deleted.',
  );
