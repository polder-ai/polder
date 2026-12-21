/**
 * UploadsService — uploads into the shared documents folder (ADR 0020, #251).
 *
 * The filesystem agent owns the write: it puts the file into `uploads.subfolder` of its first
 * root under a name it generates, records it, and queues a normal index run
 * (ProjectsAgentClient.putUpload, behind the projects bearer token). The gateway keeps a row per
 * upload (table `uploads`: uploader, display name, stored name, size, sha256, time), so only the
 * uploader sees its status and deletes it. Rules:
 *   - Administrators only: the route's UploadsAdminGuard decides; `capability` uses the same
 *     rules as RoleGuard (isAdministrator) to choose `autoTarget`.
 *   - Uploads depend on projects: 404 `projects_disabled` while they are off; the size cap is
 *     the runtime setting `projects.maxFileSizeMb` (#307), the type list
 *     `projects.allowedExtensions`; the same checks as a project upload, in the same order:
 *     size → extension allow-list → content sniff → agent.
 *   - Ownership: an unknown id, a malformed one, and an upload of another user are all 404
 *     `upload_not_found`.
 *   - Status: the agent's (`waiting` until an index run picks the file up), with the shared run's
 *     progress. When the agent does not answer, the upload reads `waiting` with `index: null`;
 *     when it no longer knows the upload, `failed` with `file_missing`.
 *   - Delete: the agent removes the file only while it still has the uploaded content, else 409
 *     `upload_changed` and the file and the row stay.
 *   - Logs carry upload ids, user ids, sizes and sha256 only: never a file name.
 */

import { createHash, randomUUID } from 'node:crypto';

import { HttpException, Inject, Injectable, Logger, Optional } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import {
  PROJECT_ID_PATTERN,
  type CreateUploadResponse,
  type DeleteUploadResponse,
  type GetUploadResponse,
  type ProjectDocumentErrorCode,
  type ProjectDocumentExtension,
  type ProjectsCapability,
  type Upload,
  type UploadStatus,
  type UploadsCapability,
} from '@polder-ai/shared-types';
import type { Request } from 'express';
import { Repository } from 'typeorm';

import { normaliseGroup } from '../access/access-resolver';
import { AdminSessionService } from '../admin/admin-session.service';
import type { SessionPayload } from '../auth/session.types';
import type { PolderConfig, ProjectsConfig } from '../config/configuration';
import { contentMatchesExtension } from '../documents/magic-bytes';
import { IndexStatusClient } from '../index-status/index-status.client';
import { parseIndexStatus } from '../index-status/index-status.service';
import { UploadEntity } from '../persistence/entities/upload.entity';
import { UPLOAD_REPOSITORY } from '../persistence/persistence.module';
import { projectDocumentDisplayName, projectDocumentExtension } from '../projects/project-names';
import {
  ProjectsAgentClient,
  ProjectsAgentHttpError,
  ProjectsAgentUnavailableError,
  type ProjectsCallOptions,
} from '../projects/projects.client';
import {
  mapAgentError,
  projectAgentUnavailable,
  projectContentMismatch,
  projectError,
  projectFileTooLarge,
  projectTypeNotAllowed,
} from '../projects/projects.errors';
import { ProjectsService } from '../projects/projects.service';
import { PROJECTS_CONFIG } from '../projects/projects.tokens';

import {
  uploadChanged,
  uploadFileTooSmall,
  uploadNotFound,
  uploadTargetNetworkShare,
  uploadTargetUnavailable,
} from './uploads.errors';

/** An uploaded file as the controller hands it over (multer's memory storage). */
export interface UploadedFileInput {
  /** The client's file name: only its extension and a cleaned display name are kept. */
  originalName: string;
  buffer: Buffer;
}

/** How long the agent's answer on its documents folder is reused for the capability. */
export const UPLOADS_FOLDER_CACHE_MS = 15_000;

const MIB = 1024 * 1024;

/**
 * True when the request is an administrator's, by the rules of RoleGuard with `@RequireAdmin()`:
 * in single-user mode the `polder_admin` cookie, with sign-in on the configured admin group
 * (compared case-insensitively); no admin group configured means nobody.
 */
export function isAdministrator(
  req: Request,
  config: ConfigService<PolderConfig>,
  adminSessions?: AdminSessionService,
): boolean {
  if (adminSessions?.mode === 'single-user') return adminSessions.isAdmin(req);
  const group = config.get<PolderConfig['identity']>('identity')?.keycloak?.adminGroup;
  if (typeof group !== 'string' || group.length === 0) return false;
  const session = (req as Request & { session?: SessionPayload }).session;
  const groups = (session?.groups ?? []).filter((g): g is string => typeof g === 'string');
  return groups.map(normaliseGroup).includes(normaliseGroup(group));
}

@Injectable()
export class UploadsService {
  private readonly logger = new Logger(UploadsService.name);

  private folderCache: { at: number; writable: Promise<boolean> } | null = null;

  constructor(
    @Inject(PROJECTS_CONFIG) private readonly cfg: ProjectsConfig,
    @Inject(UPLOAD_REPOSITORY) private readonly uploads: Repository<UploadEntity>,
    private readonly projects: ProjectsService,
    private readonly agent: ProjectsAgentClient,
    private readonly indexStatus: IndexStatusClient,
    private readonly config: ConfigService<PolderConfig>,
    @Optional() private readonly adminSessions?: AdminSessionService,
  ) {}

  /* ---- routes ------------------------------------------------------------------------------ */

  /** POST /api/uploads: check the file, have the agent write it, keep the row. */
  async create(
    userId: string,
    file: UploadedFileInput | undefined,
    options: ProjectsCallOptions = {},
  ): Promise<CreateUploadResponse> {
    this.projects.assertEnabled();
    if (!file || !file.buffer || file.buffer.length === 0) {
      throw projectError(400, 'project_file_missing', 'No file received.', 'file');
    }
    const size = file.buffer.length;
    const maxMb = this.projects.maxFileSizeMb();
    const maxBytes = Math.floor(maxMb * MIB);
    if (size > maxBytes) throw projectFileTooLarge(maxMb);
    const extension = projectDocumentExtension(file.originalName);
    if (extension === null || !this.cfg.allowedExtensions.includes(extension)) {
      throw projectTypeNotAllowed();
    }
    if (!contentMatchesExtension(file.buffer, extension)) throw projectContentMismatch();
    if (!this.agent.configured) throw projectAgentUnavailable();

    const id = randomUUID();
    const displayName = projectDocumentDisplayName(file.originalName, extension);
    const digest = createHash('sha256').update(file.buffer).digest('hex');
    let storedName: string;
    try {
      const stored = await this.agent.putUpload(
        id,
        extension,
        file.buffer,
        maxBytes,
        displayName,
        options,
      );
      storedName = stored.storedName;
    } catch (err) {
      this.logger.warn({
        msg: 'upload: the documents folder did not take the file',
        uploadId: id,
        userId,
        sha256: digest,
        reason: err instanceof ProjectsAgentHttpError ? err.detail || err.status : 'agent',
      });
      throw mapUploadAgentError(err);
    }
    // The cache said the folder could take files; it just did.
    this.folderCache = null;
    const row = Object.assign(new UploadEntity(), {
      id,
      userId,
      displayName,
      storedName,
      extension,
      size,
      sha256: digest,
      createdAt: Date.now(),
    });
    try {
      await this.uploads.insert(row);
    } catch (err) {
      // Without a row nobody could see or delete the file: take it out again.
      await this.agent.deleteUpload(id, options).catch(() => false);
      throw err;
    }
    this.logger.log({
      msg: 'upload: written into the documents folder',
      uploadId: id,
      userId,
      size,
      sha256: digest,
    });
    return { upload: toUpload(row, 'waiting', null) };
  }

  /** GET /api/uploads/:id: the caller's upload with its live status and the run's progress. */
  async get(
    userId: string,
    uploadId: string,
    options: ProjectsCallOptions = {},
  ): Promise<GetUploadResponse> {
    const row = await this.owned(userId, uploadId);
    try {
      const live = await this.agent.getUpload(uploadId, options);
      return { upload: toUpload(row, live.status, live.errorCode), index: live.index };
    } catch (err) {
      if (err instanceof ProjectsAgentHttpError && err.status === 404) {
        return { upload: toUpload(row, 'failed', 'file_missing'), index: null };
      }
      if (err instanceof ProjectsAgentUnavailableError) {
        return { upload: toUpload(row, 'waiting', null), index: null };
      }
      throw mapAgentError(err);
    }
  }

  /** DELETE /api/uploads/:id: the agent removes the unchanged file, then the row goes. */
  async remove(
    userId: string,
    uploadId: string,
    options: ProjectsCallOptions = {},
  ): Promise<DeleteUploadResponse> {
    const row = await this.owned(userId, uploadId);
    let removed: boolean;
    try {
      removed = await this.agent.deleteUpload(uploadId, options);
    } catch (err) {
      if (err instanceof ProjectsAgentHttpError && err.status === 409 && err.detail === 'changed') {
        this.logger.log({ msg: 'upload: changed since, not deleted', uploadId, userId });
        throw uploadChanged();
      }
      if (err instanceof ProjectsAgentHttpError && err.status === 409 && err.detail === 'busy') {
        throw projectAgentUnavailable();
      }
      throw mapAgentError(err);
    }
    await this.uploads.delete({ id: row.id });
    this.logger.log({ msg: 'upload: deleted', uploadId, userId, fileRemoved: removed });
    return { id: row.id };
  }

  /* ---- capability -------------------------------------------------------------------------- */

  /**
   * CapabilitiesResponse.uploads, next to `projects`: `documents-folder` for an administrator
   * while projects are available and the agent reports a documents folder it can write to
   * (IndexStatus.uploadsFolder, cached for UPLOADS_FOLDER_CACHE_MS); `personal` (the inbox,
   * POST /api/projects/inbox) for any other user while projects are available; else null.
   */
  async capability(req: Request, projects: ProjectsCapability): Promise<UploadsCapability> {
    if (!projects.available) return { autoTarget: null };
    if (!this.isAdministrator(req)) return { autoTarget: 'personal' };
    return { autoTarget: (await this.folderWritable()) ? 'documents-folder' : null };
  }

  isAdministrator(req: Request): boolean {
    return isAdministrator(req, this.config, this.adminSessions);
  }

  private folderWritable(): Promise<boolean> {
    const now = Date.now();
    if (this.folderCache && now - this.folderCache.at < UPLOADS_FOLDER_CACHE_MS) {
      return this.folderCache.writable;
    }
    const writable = this.indexStatus
      .status()
      .then((body) => {
        const folder = parseIndexStatus(body).uploadsFolder;
        return typeof folder === 'string' && folder.length > 0;
      })
      .catch(() => false);
    this.folderCache = { at: now, writable };
    return writable;
  }

  /* ---- helpers ----------------------------------------------------------------------------- */

  private async owned(userId: string, uploadId: string): Promise<UploadEntity> {
    this.projects.assertEnabled();
    if (!PROJECT_ID_PATTERN.test(uploadId)) throw uploadNotFound();
    const row = await this.uploads.findOneBy({ id: uploadId, userId });
    if (!row) throw uploadNotFound();
    return row;
  }
}

/**
 * The HTTP error of a failed write: the agent's own refusals first, then the project mapping.
 * The folder cannot take the file (`target_unavailable`, `name_taken`) or the disk write failed
 * (`write_failed`: 507 when the disk or quota is full, 409 otherwise, e.g. no permission): all
 * are 503 `upload_target_unavailable`, since retrying later or fixing the folder is the remedy.
 * A folder on a network share (409 `remote_root`) is refused by design: 409
 * `upload_target_network_share`, which says so (#424). An agent that predates that detail
 * answers `target_unavailable` for it, which stays the 503. A file below the agent's
 * `parsers.min_file_size_bytes` (422 `too_small`) is 422 `upload_file_too_small`: the index run
 * would skip it.
 */
function mapUploadAgentError(err: unknown): HttpException {
  if (err instanceof ProjectsAgentHttpError && err.status === 422 && err.detail === 'too_small') {
    return uploadFileTooSmall();
  }
  if (err instanceof ProjectsAgentHttpError && err.status === 409 && err.detail === 'remote_root') {
    return uploadTargetNetworkShare();
  }
  if (
    err instanceof ProjectsAgentHttpError &&
    ((err.status === 409 &&
      (err.detail === 'target_unavailable' ||
        err.detail === 'name_taken' ||
        err.detail === 'write_failed')) ||
      (err.status === 507 && err.detail === 'write_failed'))
  ) {
    return uploadTargetUnavailable();
  }
  return mapAgentError(err);
}

function toUpload(
  row: UploadEntity,
  status: UploadStatus,
  errorCode: ProjectDocumentErrorCode | null,
): Upload {
  return {
    id: row.id,
    target: 'documents-folder',
    name: row.displayName,
    extension: row.extension as ProjectDocumentExtension,
    sizeBytes: row.size,
    createdAt: row.createdAt,
    status,
    errorCode: status === 'failed' ? errorCode : null,
    storedName: row.storedName,
  };
}
