/**
 * AccessAdminController over HTTP: AccessModule in a Nest application on an
 * in-memory database, the real RoleGuard, and the import route's own body
 * reader mounted as main.ts does.
 *
 * Covers every admin route with its status code and body, the RoleGuard
 * (non-admin → plain 403, the policy is not consulted), the role-rules
 * validation matrix, system-role immutability (also for the exact bodies the
 * web admin sends), optimistic concurrency, the import (size limits, strict
 * schema, the admin role, the diff, dry run writes nothing, apply is atomic),
 * audit paging, and the preview against the enforcement resolver.
 */

import { INestApplication, Logger, Module } from '@nestjs/common';
import type { MiddlewareConsumer, NestModule } from '@nestjs/common';
import { GUARDS_METADATA } from '@nestjs/common/constants';
import { ConfigModule } from '@nestjs/config';
import { Test } from '@nestjs/testing';
import type { NextFunction, Request, Response } from 'express';
import request from 'supertest';
import { DataSource } from 'typeorm';
import { ACCESS_DENIED_CODES, ACCESS_IMPORT_MAX_BYTES } from '@polder-ai/shared-types';
import type {
  AccessAdminErrorCode,
  AccessAuditEntry,
  AccessExport,
  AccessImportResult,
  AccessRole,
  UpsertAccessRoleRequest,
} from '@polder-ai/shared-types';

import { REQUIRE_ADMIN_KEY } from '../auth/required-group.decorator';
import { JsonBodyGuard } from '../admin/json-body.guard';
import { TrustedRequestGuard } from '../admin/trusted-request.guard';
import { RoleGuard } from '../auth/role.guard';
import { validateAccess } from '../config/configuration';
import { PersistenceModule } from '../persistence/persistence.module';
import { createInMemoryDataSource } from '../persistence/test-utils';

import { AccessAdminController } from './access-admin.controller';
import { ACCESS_ADMIN_IMPORT_PATH, accessImportBodyParser } from './access-admin.dto';
import { AccessAuditService } from './access-audit.service';
import { AccessPolicyService } from './access-policy.service';
import { AccessModule } from './access.module';
import {
  ADMIN_GROUP,
  REQUIRED_GROUP,
  ROLE_GROUP_PREFIXES,
  auditRows,
  customRole,
} from './access.test-utils';

const BASE = '/api/access-admin';
const ADMIN_ERROR_CODES: AccessAdminErrorCode[] = [
  'invalid',
  'immutable',
  'duplicate',
  'version_conflict',
  'not_found',
  'system_role',
  'too_many_roles',
  'too_large',
];
const agent = { endpoint: 'http://127.0.0.1:1', timeoutMs: 1, topK: 1 };
const ALL_ON = { localChat: true, documents: true };

/** Request bodies as the table rows build them. */
// eslint-disable-next-line @typescript-eslint/no-explicit-any
type Loose = Record<string, any>;

function config(enabled: boolean) {
  return () => ({
    access: validateAccess({ enabled, roleGroupPrefixes: [...ROLE_GROUP_PREFIXES] }),
    identity: {
      cookieName: 'uid',
      cookieMaxAgeMs: 1,
      requireHttps: false,
      keycloak: { enabled: true, requiredGroup: REQUIRED_GROUP, adminGroup: ADMIN_GROUP },
    },
    agents: { confluence: agent, jira: agent, filesystem: agent },
    // TrustedRequestGuard: the gateway's port, no dev-server origin, no web build served.
    api: { port: 3000, corsOrigins: [], webRoot: '' },
  });
}

/** The Host every request sends: the gateway on loopback (TrustedRequestGuard). */
const HOST = '127.0.0.1:3000';

/** Stands in for the AuthGuard: the session comes from test headers. */
function fakeSession(req: Request, _res: Response, next: NextFunction): void {
  const groups = req.header('x-test-groups');
  if (groups !== undefined) {
    (req as Request & { session?: unknown }).session = {
      sub: req.header('x-test-sub') ?? 'user-sub',
      username: req.header('x-test-user') ?? 'user',
      authorized: true,
      groups: groups ? groups.split(',') : [],
      iat: 0,
      exp: 0,
    };
  }
  next();
}

@Module({})
class FakeAuthModule implements NestModule {
  configure(consumer: MiddlewareConsumer): void {
    consumer.apply(fakeSession).forRoutes('*');
  }
}

interface BootOptions {
  enabled?: boolean;
  ds?: DataSource;
}

describe('AccessAdminController (HTTP)', () => {
  let ds: DataSource;
  let app: INestApplication;
  let policy: AccessPolicyService;

  beforeAll(() => {
    for (const level of ['log', 'warn', 'error', 'debug'] as const) {
      jest.spyOn(Logger.prototype, level).mockImplementation(() => undefined);
    }
  });
  afterAll(() => {
    jest.restoreAllMocks();
  });

  async function boot(opts: BootOptions = {}): Promise<void> {
    ds = opts.ds ?? (await createInMemoryDataSource());
    const moduleRef = await Test.createTestingModule({
      imports: [
        ConfigModule.forRoot({
          isGlobal: true,
          ignoreEnvFile: true,
          load: [config(opts.enabled ?? true)],
        }),
        PersistenceModule.forTesting(ds),
        AccessModule,
        FakeAuthModule,
      ],
    }).compile();
    app = moduleRef.createNestApplication({ logger: false });
    // As main.ts: the import route's own reader, before Nest's global parser.
    app.use(ACCESS_ADMIN_IMPORT_PATH, accessImportBodyParser());
    await app.init();
    policy = app.get(AccessPolicyService);
  }

  async function shutdown(): Promise<void> {
    await app.close();
    if (ds.isInitialized) await ds.destroy();
  }

  // Every request names the gateway as its Host, as a browser on the gateway's origin does.
  const http = () => request.agent(app.getHttpServer()).set('Host', HOST);
  const asAdmin = (req: request.Test): request.Test =>
    req
      .set('x-test-groups', `${ADMIN_GROUP},${REQUIRED_GROUP}`)
      .set('x-test-sub', 'admin-sub')
      .set('x-test-user', 'admin')
      .set('X-Request-ID', 'req-42');
  const get = (path: string) => asAdmin(http().get(BASE + path));
  const post = (path: string, body?: unknown) =>
    asAdmin(http().post(BASE + path)).send(body as object);
  const put = (path: string, body: unknown) =>
    asAdmin(http().put(BASE + path)).send(body as object);
  const del = (path: string) => asAdmin(http().delete(BASE + path));

  const ACTOR = { sub: 'seed-admin', name: 'seed', requestId: '' };
  const roleOf = async (kind: AccessRole['kind']): Promise<AccessRole> =>
    (await policy.listRoles()).find((r) => r.kind === kind) as AccessRole;
  const exportNow = async (): Promise<AccessExport> => (await get('/export').expect(200)).body;
  /** Policy data without the export timestamp, for before/after comparisons. */
  const policyState = async () => {
    const { roles } = await policy.exportPolicy();
    return { roles };
  };

  /* ---- guard -------------------------------------------------------------- */

  describe('RoleGuard + @RequireAdmin()', () => {
    beforeAll(() => boot());
    afterAll(() => shutdown());

    it('sits on the controller class, not on the access policy', () => {
      expect(Reflect.getMetadata(GUARDS_METADATA, AccessAdminController)).toEqual([
        TrustedRequestGuard,
        RoleGuard,
        JsonBodyGuard,
      ]);
      expect(Reflect.getMetadata(REQUIRE_ADMIN_KEY, AccessAdminController)).toBe(true);
    });

    // Always three values: with fewer, Jest would pass its done callback as `body`.
    const routes: [string, string, unknown][] = [
      ['get', '/status', undefined],
      ['get', '/roles', undefined],
      ['get', '/roles/some-id', undefined],
      ['post', '/roles', customRole()],
      ['put', '/roles/some-id', { ...customRole(), version: 1 }],
      ['delete', '/roles/some-id', undefined],
      ['post', '/preview', {}],
      ['get', '/audit?limit=50', undefined],
      ['get', '/export', undefined],
      ['post', '/import', { dryRun: false, data: {} }],
    ];

    it.each(routes)(
      '%s %s: 403 for a non-admin whose role grants everything',
      async (method, path, body) => {
        // A role that grants every source and feature: the admin API ignores it.
        if ((await policy.listRoles()).length === 2) {
          await policy.createRole(
            customRole({
              groupName: 'Team_Power',
              label: 'Power',
              sources: ['confluence', 'jira', 'filesystem'],
              features: ALL_ON,
            }),
            ACTOR,
          );
        }
        const before = (await auditRows(ds)).length;
        const req = (http() as unknown as Record<string, (p: string) => request.Test>)[method]!(
          BASE + path,
        )
          .set('x-test-groups', `${REQUIRED_GROUP},Team_Power`)
          .set('x-test-sub', 'user-sub');
        const res = await (body === undefined ? req : req.send(body as object));
        expect(res.status).toBe(403);
        // The RoleGuard's own 403, not an AccessAdminErrorBody or a policy 403.
        expect([...ACCESS_DENIED_CODES, ...ADMIN_ERROR_CODES]).not.toContain(res.body.code);
        expect(res.body.field).toBeUndefined();
        expect((await auditRows(ds)).length).toBe(before);
      },
    );

    it('403 without a session, 200 for the admin group', async () => {
      expect((await http().get(`${BASE}/status`)).status).toBe(403);
      expect((await http().get(`${BASE}/status`).set('x-test-groups', '')).status).toBe(403);
      expect((await get('/status')).status).toBe(200);
    });
  });

  /* ---- routes ------------------------------------------------------------- */

  describe('routes and bodies', () => {
    beforeEach(() => boot());
    afterEach(() => shutdown());

    it('GET /status is the policy status', async () => {
      const res = await get('/status').expect(200);
      expect(res.body).toEqual(policy.status());
      expect(res.body).toEqual(
        expect.objectContaining({
          enabled: true,
          adminGroup: ADMIN_GROUP,
          requiredGroup: REQUIRED_GROUP,
        }),
      );
    });

    it('GET /roles lists { roles }; GET /roles/:id one role, 404 not_found when unknown', async () => {
      const list = await get('/roles').expect(200);
      expect(list.body.roles.map((r: AccessRole) => r.kind)).toEqual(['admin', 'default']);
      const one = await get(`/roles/${list.body.roles[1].id}`).expect(200);
      expect(one.body).toEqual(list.body.roles[1]);
      const missing = await get('/roles/nope').expect(404);
      expect(missing.body).toEqual({
        statusCode: 404,
        code: 'not_found',
        message: 'This role does not exist (any more).',
      });
    });

    it('POST /roles: 201 with the role and notices; audited with the session actor', async () => {
      const res = await post('/roles', customRole()).expect(201);
      expect(res.body.role).toEqual(
        expect.objectContaining({
          kind: 'custom',
          groupName: 'Team_Finance',
          version: 1,
          updatedBy: 'admin-sub',
        }),
      );
      expect(res.body.notices).toEqual([{ code: 'relogin_required' }]);
      const row = (await auditRows(ds)).at(-1)!;
      expect(row).toEqual(
        expect.objectContaining({
          action: 'role.created',
          actorSub: 'admin-sub',
          actorName: 'admin',
          requestId: 'req-42',
          targetId: res.body.role.id,
          targetLabel: 'Finance',
          beforeJson: '',
        }),
      );
      expect(JSON.parse(row.afterJson)).toEqual(res.body.role);
    });

    it('PUT /roles/:id: 200, version +1, before and after audited', async () => {
      const { body: created } = await post('/roles', customRole()).expect(201);
      const res = await put(`/roles/${created.role.id}`, {
        ...customRole({ sources: ['filesystem', 'jira'] }),
        version: 1,
      }).expect(200);
      expect(res.body.role.version).toBe(2);
      expect(res.body.role.sources).toEqual(['filesystem', 'jira']);
      expect(res.body.notices).toEqual([]);
      const row = (await auditRows(ds)).at(-1)!;
      expect(row.action).toBe('role.updated');
      expect(JSON.parse(row.beforeJson).sources).toEqual(['filesystem']);
      expect(JSON.parse(row.afterJson).sources).toEqual(['filesystem', 'jira']);
    });

    it('DELETE /roles/:id: 204 without a body, audited; afterwards 404', async () => {
      const { body: created } = await post('/roles', customRole()).expect(201);
      const res = await del(`/roles/${created.role.id}`).expect(204);
      expect(res.text).toBe('');
      await get(`/roles/${created.role.id}`).expect(404);
      const row = (await auditRows(ds)).at(-1)!;
      expect(row).toEqual(expect.objectContaining({ action: 'role.deleted', afterJson: '' }));
      expect(JSON.parse(row.beforeJson).id).toBe(created.role.id);
      await del(`/roles/${created.role.id}`).expect(404);
    });

    it('GET /export: schema version 1 with the roles, no ids', async () => {
      const res = await get('/export').expect(200);
      expect(Object.keys(res.body).sort()).toEqual(['exportedAt', 'roles', 'schemaVersion']);
      expect(res.body.schemaVersion).toBe(1);
      expect(Number.isNaN(Date.parse(res.body.exportedAt))).toBe(false);
      expect(res.body.roles.map((r: { kind: string }) => r.kind)).toEqual(['admin', 'default']);
      expect(res.body.roles[0].id).toBeUndefined();
    });
  });

  /* ---- validation matrix -------------------------------------------------- */

  describe('validation matrix: POST /roles', () => {
    let existing: AccessRole;
    let auditBefore: number;

    beforeAll(async () => {
      await boot();
      existing = (
        await policy.createRole(
          customRole({ groupName: 'Team_Existing', label: 'Existing' }),
          ACTOR,
        )
      ).role;
      auditBefore = (await auditRows(ds)).length;
    });
    afterAll(() => shutdown());

    it.each<[string, Loose | unknown[], number, string, string]>([
      ['a body that is no object', [], 400, 'invalid', 'body'],
      ['an unknown key', { ...customRole(), id: 'x' }, 400, 'invalid', 'id'],
      [
        'a missing key',
        (({ features: _f, ...rest }) => rest)(customRole()),
        400,
        'invalid',
        'features',
      ],
      ['a version on create', { ...customRole(), version: 1 }, 400, 'invalid', 'version'],
      ['no group name', { ...customRole(), groupName: '' }, 400, 'invalid', 'groupName'],
      ['group name null', { ...customRole(), groupName: null }, 400, 'invalid', 'groupName'],
      [
        'group name over 64 characters',
        { ...customRole(), groupName: `Team_${'x'.repeat(63)}` },
        400,
        'invalid',
        'groupName',
      ],
      [
        'group name with a slash',
        { ...customRole(), groupName: 'Team_Finance/Leads' },
        400,
        'invalid',
        'groupName',
      ],
      [
        'group name starting with _',
        { ...customRole(), groupName: '_Team_Finance' },
        400,
        'invalid',
        'groupName',
      ],
      [
        'group name without a prefix',
        { ...customRole(), groupName: 'G_Finance' },
        400,
        'invalid',
        'groupName',
      ],
      [
        'the requiredGroup',
        { ...customRole(), groupName: 'polder_users' },
        400,
        'invalid',
        'groupName',
      ],
      [
        'the adminGroup',
        { ...customRole(), groupName: 'POLDER_ADMINS' },
        400,
        'invalid',
        'groupName',
      ],
      [
        'a group already bound',
        { ...customRole(), groupName: 'team_existing' },
        409,
        'duplicate',
        'groupName',
      ],
      ['no label', { ...customRole(), label: '   ' }, 400, 'invalid', 'label'],
      [
        'label over 60 characters',
        { ...customRole(), label: 'x'.repeat(61) },
        400,
        'invalid',
        'label',
      ],
      ['a label in use', { ...customRole(), label: 'standard' }, 409, 'duplicate', 'label'],
      [
        'description over 500',
        { ...customRole(), description: 'x'.repeat(501) },
        400,
        'invalid',
        'description',
      ],
      ['enabled not a boolean', { ...customRole(), enabled: 'yes' }, 400, 'invalid', 'enabled'],
      ['sources "all"', { ...customRole(), sources: 'all' }, 400, 'invalid', 'sources'],
      [
        'an unknown source',
        { ...customRole(), sources: ['sharepoint'] },
        400,
        'invalid',
        'sources[0]',
      ],
      [
        'a source twice',
        { ...customRole(), sources: ['jira', 'jira'] },
        400,
        'invalid',
        'sources[1]',
      ],
      ['local chat without a source', { ...customRole(), sources: [] }, 400, 'invalid', 'sources'],
      [
        'a feature that is no boolean',
        { ...customRole(), features: { localChat: true, documents: 'yes' } },
        400,
        'invalid',
        'features.documents',
      ],
      [
        'a missing feature',
        { ...customRole(), features: { localChat: true } },
        400,
        'invalid',
        'features.documents',
      ],
      [
        'an unknown feature',
        { ...customRole(), features: { ...customRole().features, extra: false } },
        400,
        'invalid',
        'features.extra',
      ],
      ['a removed key (models)', { ...customRole(), models: [] }, 400, 'invalid', 'models'],
    ])('%s → %i %s (%s)', async (_name, body, status, code, field) => {
      const res = await post('/roles', body);
      expect(res.status).toBe(status);
      expect(res.body).toEqual({ statusCode: status, code, message: expect.any(String), field });
      expect(res.body.message.length).toBeGreaterThan(0);
    });

    it('PUT: version required and a number; unknown id is 404', async () => {
      const path = `/roles/${existing.id}`;
      const body = customRole({ groupName: 'Team_Existing', label: 'Existing' });
      expect((await put(path, body)).body).toEqual(
        expect.objectContaining({ code: 'invalid', field: 'version' }),
      );
      expect((await put(path, { ...body, version: '1' })).body.field).toBe('version');
      expect((await put('/roles/unknown', { ...body, version: 1 })).status).toBe(404);
    });

    it('none of the rejected writes stored anything', async () => {
      expect((await policy.listRoles()).length).toBe(3);
      expect((await auditRows(ds)).length).toBe(auditBefore);
    });

    it('more than 100 custom roles is 400 too_many_roles', async () => {
      for (let i = 0; i < 99; i += 1) {
        await policy.createRole(
          customRole({ groupName: `Team_Bulk_${i}`, label: `Bulk ${i}` }),
          ACTOR,
        );
      }
      const res = await post('/roles', customRole()).expect(400);
      expect(res.body.code).toBe('too_many_roles');
    });
  });

  /* ---- system roles -------------------------------------------------------- */

  describe('system roles', () => {
    beforeEach(() => boot());
    afterEach(() => shutdown());

    /** The admin role as the web admin sends it: exactly what it read. */
    function webAdminBody(role: AccessRole): UpsertAccessRoleRequest {
      return {
        groupName: null,
        label: role.label,
        description: role.description,
        enabled: true,
        sources: 'all',
        features: ALL_ON,
        version: role.version,
      };
    }

    it('the admin role as the web sends it: saved unchanged, only the version moves', async () => {
      const admin = await roleOf('admin');
      const res = await put(`/roles/${admin.id}`, webAdminBody(admin)).expect(200);
      expect(res.body.role).toEqual({
        ...admin,
        version: admin.version + 1,
        updatedAt: expect.any(Number),
        updatedBy: 'admin-sub',
      });
      expect(res.body.notices).toEqual([]);
    });

    it.each<[string, Loose, string]>([
      ['groupName', { groupName: 'Team_Admins' }, 'groupName'],
      ['label', { label: 'Beheer' }, 'label'],
      ['description', { description: 'Alles' }, 'description'],
      ['enabled', { enabled: false }, 'enabled'],
      ['sources', { sources: ['jira'] }, 'sources'],
      ['features', { features: { ...ALL_ON, documents: false } }, 'features'],
    ])('the admin role: %s is immutable', async (_name, change, field) => {
      const admin = await roleOf('admin');
      const res = await put(`/roles/${admin.id}`, { ...webAdminBody(admin), ...change }).expect(
        400,
      );
      expect(res.body).toEqual(expect.objectContaining({ code: 'immutable', field }));
      expect(await roleOf('admin')).toEqual(admin);
    });

    it('the default role as the web sends it: everything but the binding', async () => {
      const def = await roleOf('default');
      const body: UpsertAccessRoleRequest = {
        groupName: null,
        label: 'Everyone',
        description: 'Local only',
        enabled: true,
        sources: ['confluence', 'jira'],
        features: { localChat: true, documents: false },
        version: def.version,
      };
      const res = await put(`/roles/${def.id}`, body).expect(200);
      expect(res.body.role).toEqual(
        expect.objectContaining({
          kind: 'default',
          label: 'Everyone',
          sources: ['confluence', 'jira'],
          features: { localChat: true, documents: false },
        }),
      );
    });

    it.each<[string, Loose, string]>([
      ['a group binding', { groupName: 'Team_Everyone' }, 'groupName'],
      ['switched off', { enabled: false }, 'enabled'],
    ])('the default role: %s is refused', async (_name, change, field) => {
      const def = await roleOf('default');
      const body = {
        groupName: null,
        label: def.label,
        description: def.description,
        enabled: true,
        sources: def.sources,
        features: def.features,
        version: def.version,
        ...change,
      };
      const res = await put(`/roles/${def.id}`, body).expect(400);
      expect(res.body).toEqual(expect.objectContaining({ code: 'immutable', field }));
    });

    it('DELETE of a system role is 400 system_role', async () => {
      for (const kind of ['admin', 'default'] as const) {
        const role = await roleOf(kind);
        const res = await del(`/roles/${role.id}`).expect(400);
        expect(res.body.code).toBe('system_role');
      }
      expect((await policy.listRoles()).length).toBe(2);
    });
  });

  /* ---- optimistic concurrency ---------------------------------------------- */

  describe('optimistic concurrency', () => {
    beforeEach(() => boot());
    afterEach(() => shutdown());

    it('the second save from the same version gets 409 version_conflict; the first one stays', async () => {
      const { body: created } = await post('/roles', customRole()).expect(201);
      const path = `/roles/${created.role.id}`;
      const loaded: AccessRole = (await get(path).expect(200)).body;

      const first = await put(path, {
        ...customRole({ label: 'Eerste' }),
        version: loaded.version,
      }).expect(200);
      expect(first.body.role.version).toBe(loaded.version + 1);

      const second = await put(path, {
        ...customRole({ label: 'Tweede' }),
        version: loaded.version,
      }).expect(409);
      expect(second.body).toEqual({
        statusCode: 409,
        code: 'version_conflict',
        message: 'Someone else changed this role in the meantime. Reload the role.',
        field: 'version',
      });
      expect((await get(path)).body.label).toBe('Eerste');
      expect((await auditRows(ds)).filter((r) => r.action === 'role.updated')).toHaveLength(1);

      // Reloaded: the current version saves again.
      await put(path, {
        ...customRole({ label: 'Tweede' }),
        version: first.body.role.version,
      }).expect(200);
    });
  });

  /* ---- import ------------------------------------------------------------------ */

  describe('export and import', () => {
    beforeEach(() => boot());
    afterEach(() => shutdown());

    const importBody = (dryRun: boolean, data: AccessExport) => ({ dryRun, data });
    const postRaw = (path: string, text: string) =>
      asAdmin(http().post(BASE + path))
        .set('Content-Type', 'application/json')
        .send(text);

    it('over the global 100 kB but within ACCESS_IMPORT_MAX_BYTES: accepted on /import only', async () => {
      const text = JSON.stringify(importBody(true, await exportNow())) + ' '.repeat(150_000);
      expect(Buffer.byteLength(text)).toBeGreaterThan(100 * 1024);
      expect(Buffer.byteLength(text)).toBeLessThan(ACCESS_IMPORT_MAX_BYTES);
      const res = await postRaw('/import', text).expect(200);
      expect(res.body).toEqual(
        expect.objectContaining({ dryRun: true, roles: [], unchangedRoles: 2 }),
      );

      // Every other route keeps Express's default limit.
      const preview = await postRaw(
        '/preview',
        JSON.stringify({ groups: [] }) + ' '.repeat(150_000),
      );
      expect(preview.status).toBe(413);
      // …and still parses ordinary JSON bodies.
      expect((await post('/preview', { inAdminGroup: true }).expect(200)).body.admittedVia).toBe(
        'admin_group',
      );
    });

    it('above ACCESS_IMPORT_MAX_BYTES: 413 too_large, nothing written', async () => {
      const before = await policyState();
      const text =
        JSON.stringify(importBody(false, await exportNow())) + ' '.repeat(ACCESS_IMPORT_MAX_BYTES);
      const res = await postRaw('/import', text).expect(413);
      expect(res.body).toEqual({
        statusCode: 413,
        code: 'too_large',
        message: `The import file is larger than ${ACCESS_IMPORT_MAX_BYTES / 1024} KB.`,
      });
      expect(await policyState()).toEqual(before);
    });

    it('malformed JSON is 400 invalid (body)', async () => {
      const res = await postRaw('/import', '{"dryRun": true, "data": ').expect(400);
      expect(res.body).toEqual(expect.objectContaining({ code: 'invalid', field: 'body' }));
    });

    it('an unknown key is 400 invalid with its field; so is another schemaVersion', async () => {
      const data = (await exportNow()) as unknown as Loose;
      data['roles'][1].id = 'abc';
      const res = await post('/import', importBody(true, data as AccessExport)).expect(400);
      expect(res.body).toEqual(expect.objectContaining({ code: 'invalid', field: 'roles[1].id' }));

      const v3 = { ...(await exportNow()), schemaVersion: 3 };
      expect(
        (await post('/import', importBody(true, v3 as unknown as AccessExport))).body.field,
      ).toBe('schemaVersion');
    });

    it.each([true, false])('the admin role cannot be changed (dryRun %s)', async (dryRun) => {
      const before = await policyState();
      const data = await exportNow();
      data.roles[0] = { ...data.roles[0]!, sources: ['jira'] };
      const res = await post('/import', importBody(dryRun, data)).expect(400);
      expect(res.body).toEqual(
        expect.objectContaining({ code: 'immutable', field: 'roles[0].sources' }),
      );
      expect(await policyState()).toEqual(before);
    });

    it('dry run: the correct diff, and nothing written', async () => {
      const gone = (
        await policy.createRole(customRole({ groupName: 'Team_Gone', label: 'Gone' }), ACTOR)
      ).role;
      const data = await exportNow();
      data.roles[1] = { ...data.roles[1]!, sources: ['filesystem'], label: 'Everyone' };
      data.roles = data.roles.filter((r) => r.groupName !== 'Team_Gone');
      data.roles.push({ kind: 'custom', ...customRole() } as AccessExport['roles'][number]);

      const before = await policyState();
      const auditBefore = (await auditRows(ds)).length;
      const version = policy.policyVersion;

      const res = await post('/import', importBody(true, data)).expect(200);
      const result: AccessImportResult = res.body;
      expect(result.dryRun).toBe(true);
      expect(result.auditId).toBeNull();
      expect(result.unchangedRoles).toBe(1);
      expect(result.roles.map((r) => [r.change, r.kind, r.label])).toEqual([
        ['update', 'default', 'Everyone'],
        ['create', 'custom', 'Finance'],
        ['delete', 'custom', 'Gone'],
      ]);
      expect(result.roles[0]!.before?.sources).toEqual(['confluence', 'jira', 'filesystem']);
      expect(result.roles[0]!.after?.sources).toEqual(['filesystem']);
      expect(result.roles[2]!.before?.groupName).toBe(gone.groupName);
      expect(result.notices).toContainEqual({ code: 'relogin_required', roleLabel: 'Finance' });

      expect(await policyState()).toEqual(before);
      expect((await auditRows(ds)).length).toBe(auditBefore);
      expect(policy.policyVersion).toBe(version);
    });

    it('apply: the same diff, applied in one transaction with one import.applied row', async () => {
      await policy.createRole(customRole({ groupName: 'Team_Gone', label: 'Gone' }), ACTOR);
      const data = await exportNow();
      data.roles = data.roles.filter((r) => r.groupName !== 'Team_Gone');
      data.roles.push({ kind: 'custom', ...customRole() } as AccessExport['roles'][number]);
      const auditBefore = (await auditRows(ds)).length;

      const dry: AccessImportResult = (await post('/import', importBody(true, data)).expect(200))
        .body;
      const res = await post('/import', importBody(false, data)).expect(200);
      const applied: AccessImportResult = res.body;
      expect(applied.dryRun).toBe(false);
      expect({ ...applied, dryRun: true, auditId: null }).toEqual(dry);

      const rows = await auditRows(ds);
      expect(rows.length).toBe(auditBefore + 1);
      const row = rows.at(-1)!;
      expect(row).toEqual(
        expect.objectContaining({
          id: applied.auditId,
          action: 'import.applied',
          actorSub: 'admin-sub',
        }),
      );
      expect(JSON.parse(row.beforeJson).roles.map((r: { label: string }) => r.label)).toContain(
        'Gone',
      );
      // The snapshot is in export form.
      expect(JSON.parse(row.afterJson)).toEqual({ roles: data.roles });

      const exported = await exportNow();
      expect(exported.roles.map((r) => r.label)).toEqual(['Administrator', 'Standard', 'Finance']);

      // The same data again changes nothing and writes no audit row.
      const again: AccessImportResult = (
        await post('/import', importBody(false, exported)).expect(200)
      ).body;
      expect(again).toEqual(expect.objectContaining({ roles: [], auditId: null }));
      expect((await auditRows(ds)).length).toBe(auditBefore + 1);
    });

    it('apply is atomic: a failure inside the transaction leaves everything as it was', async () => {
      await policy.createRole(customRole({ groupName: 'Team_Gone', label: 'Gone' }), ACTOR);
      const data = await exportNow();
      data.roles = data.roles.filter((r) => r.groupName !== 'Team_Gone');
      data.roles.push({ kind: 'custom', ...customRole() } as AccessExport['roles'][number]);
      data.roles[1] = { ...data.roles[1]!, label: 'Everyone' };
      const before = await policyState();
      const auditBefore = (await auditRows(ds)).length;

      // The audit row is the last write of the transaction: fail there.
      const record = jest.spyOn(app.get(AccessAuditService), 'record').mockImplementation(() => {
        throw new Error('disk full');
      });
      try {
        expect((await post('/import', importBody(false, data))).status).toBe(500);
      } finally {
        record.mockRestore();
      }
      expect(await policyState()).toEqual(before);
      expect((await auditRows(ds)).length).toBe(auditBefore);

      // A rule broken by a later role also writes nothing of the earlier ones.
      data.roles.push({
        kind: 'custom',
        ...customRole({ groupName: 'Team_Bad', label: 'Bad', sources: [] }),
      } as AccessExport['roles'][number]);
      const res = await post('/import', importBody(false, data)).expect(400);
      expect(res.body.field).toBe('roles[3].sources');
      expect(await policyState()).toEqual(before);
    });
  });

  /* ---- audit ---------------------------------------------------------------- */

  describe('audit paging', () => {
    beforeEach(() => boot());
    afterEach(() => shutdown());

    it('newest first, 50 per page, a cursor through all rows without gaps or doubles', async () => {
      // All in the same millisecond: the cursor must break ties on the id.
      // Boot wrote 2 `seed` rows: the two system roles.
      const { role } = await policy.createRole(customRole(), ACTOR, 5_000);
      for (let version = 1; version <= 117; version += 1) {
        const label = `Finance ${version}`;
        await policy.updateRole(role.id, { ...customRole({ label }), version }, ACTOR, 5_000);
      }
      const total = (await auditRows(ds)).length;
      expect(total).toBe(120);

      const seen: AccessAuditEntry[] = [];
      const sizes: number[] = [];
      let cursor: string | null = null;
      do {
        const query: string = cursor ? `cursor=${encodeURIComponent(cursor)}&limit=50` : 'limit=50';
        const res = await get(`/audit?${query}`).expect(200);
        sizes.push(res.body.entries.length);
        seen.push(...res.body.entries);
        cursor = res.body.nextCursor;
      } while (cursor !== null);

      expect(sizes).toEqual([50, 50, 20]);
      expect(new Set(seen.map((e) => e.id)).size).toBe(total);
      for (let i = 1; i < seen.length; i += 1) {
        expect(seen[i - 1]!.createdAt).toBeGreaterThanOrEqual(seen[i]!.createdAt);
      }
      expect(seen.filter((e) => e.action === 'seed')).toHaveLength(2);
      expect(seen.slice(2).every((e) => e.createdAt === 5_000)).toBe(true);
      // Without a limit: the default page size.
      expect((await get('/audit').expect(200)).body.entries).toHaveLength(50);
    });

    it('roleId keeps only that role’s rows', async () => {
      const { role } = await policy.createRole(customRole(), ACTOR, 10_000);
      await policy.updateRole(
        role.id,
        { ...customRole({ label: 'Finance 2' }), version: 1 },
        ACTOR,
        20_000,
      );
      await policy.createRole(
        customRole({ groupName: 'Team_Other', label: 'Other' }),
        ACTOR,
        30_000,
      );

      const res = await get(`/audit?limit=50&roleId=${role.id}`).expect(200);
      expect(res.body.entries.map((e: AccessAuditEntry) => [e.action, e.targetId])).toEqual([
        ['role.updated', role.id],
        ['role.created', role.id],
      ]);
      expect(res.body.entries[0].before.label).toBe('Finance');
      expect(res.body.entries[0].after.label).toBe('Finance 2');
      expect(res.body.nextCursor).toBeNull();
    });

    it.each([
      ['cursor=bm90LWEtY3Vyc29y', 'cursor'],
      ['limit=0', 'limit'],
      ['limit=101', 'limit'],
      ['limit=abc', 'limit'],
      ['limit=5&limit=6', 'limit'],
    ])('%s is 400 invalid', async (query, field) => {
      const res = await get(`/audit?${query}`).expect(400);
      expect(res.body).toEqual(expect.objectContaining({ code: 'invalid', field }));
    });
  });

  /* ---- preview ---------------------------------------------------------------- */

  describe('preview', () => {
    let finance: AccessRole;

    beforeAll(async () => {
      await boot();
      finance = (await policy.createRole(customRole(), ACTOR)).role;
      await policy.createRole(
        customRole({
          groupName: 'Team_Analysts',
          label: 'Analist',
          sources: ['jira', 'confluence'],
          features: { localChat: true, documents: true },
        }),
        ACTOR,
      );
    });
    afterAll(() => shutdown());

    const previewOf = async (body: object) => (await post('/preview', body).expect(200)).body;
    const json = <T>(value: T): T => JSON.parse(JSON.stringify(value)) as T;

    it.each([
      [['Team_Finance']],
      [['team_finance', REQUIRED_GROUP]],
      [['Team_Finance', 'Team_Analysts']],
      [[REQUIRED_GROUP]],
      [[ADMIN_GROUP, 'Team_Analysts']],
      [[ADMIN_GROUP]],
    ])('groups %j: the same EffectiveAccess as enforcement', async (groups) => {
      const res = await previewOf({
        roleIds: [],
        groups,
        inRequiredGroup: false,
        inAdminGroup: false,
      });
      expect(res.admitted).toBe(true);
      expect(res.access).toEqual(json(await policy.forGroups(groups)));
      expect(res.unmatchedGroups).toEqual([]);
    });

    it('roleIds and the two flags are the same as naming the groups', async () => {
      const viaIds = await previewOf({
        roleIds: [finance.id],
        groups: [],
        inRequiredGroup: true,
        inAdminGroup: false,
      });
      expect(viaIds.access).toEqual(json(await policy.forGroups(['Team_Finance', REQUIRED_GROUP])));
      expect(viaIds.provenance.sources).toEqual([
        { source: 'filesystem', grantedBy: [{ id: finance.id, label: 'Finance' }] },
      ]);
    });

    it('not admitted: basis none, like enforcement; unknown groups are reported', async () => {
      const res = await previewOf({
        roleIds: [],
        groups: ['Team_Typo'],
        inRequiredGroup: false,
        inAdminGroup: false,
      });
      expect(res).toEqual(
        expect.objectContaining({
          admitted: false,
          admittedVia: null,
          unmatchedGroups: ['Team_Typo'],
        }),
      );
      expect(res.access).toEqual(json(await policy.forGroups(['Team_Typo'])));
    });

    it('an unknown role id is 404, a system role id 400, a bad shape 400', async () => {
      expect((await post('/preview', { roleIds: ['nope'] })).status).toBe(404);
      const admin = await roleOf('admin');
      expect((await post('/preview', { roleIds: [admin.id] })).body).toEqual(
        expect.objectContaining({ code: 'invalid', field: 'roleIds[0]' }),
      );
      expect((await post('/preview', { groups: 'Team_X' })).body.field).toBe('groups');
      expect((await post('/preview', { admin: true })).body.field).toBe('admin');
    });

    it('an empty body is a user in no group', async () => {
      const res = await asAdmin(http().post(`${BASE}/preview`)).expect(200);
      expect(res.body.admitted).toBe(false);
    });
  });

  describe('request checks (TrustedRequestGuard, JsonBodyGuard)', () => {
    beforeEach(() => boot());
    afterEach(() => shutdown());

    it('refuses a foreign Host or Origin with 403 untrusted_request, also for the admin', async () => {
      const foreignHost = await asAdmin(request(app.getHttpServer()).get(`${BASE}/status`)).set(
        'Host',
        'evil.example.test:3000',
      );
      expect(foreignHost.status).toBe(403);
      expect(foreignHost.body.code).toBe('untrusted_request');

      const foreignOrigin = await asAdmin(http().post(`${BASE}/preview`))
        .set('Origin', 'https://evil.example.test')
        .send({ groups: [] });
      expect(foreignOrigin.status).toBe(403);
      expect(foreignOrigin.body.code).toBe('untrusted_request');
    });

    it('refuses an admin write whose body is not JSON with 415', async () => {
      const res = await asAdmin(http().post(`${BASE}/preview`))
        .set('Content-Type', 'text/plain')
        .send('{"groups":[]}');
      expect(res.status).toBe(415);
    });
  });
});
