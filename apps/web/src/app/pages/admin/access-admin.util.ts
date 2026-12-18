/**
 * Helpers shared by the access pages (roles and the audit log): translated
 * labels, the role form's blocking rules as pure functions, the texts of the
 * save notices, and the diff formatter that turns two role snapshots into
 * lines such as "Sources: + Files, − Jira" or "Document analysis: off →
 * on". The audit log and the import dry run both use that formatter.
 *
 * Code that decides WHAT to say returns an I18nText (the rule messages, the
 * notices, the import file errors); the diff formatter joins lists and
 * nested labels, so it takes a translate function. Neither decides the
 * language.
 *
 * The rules mirror what the API enforces (UpsertAccessRoleRequest), so the
 * form blocks a save the server would reject anyway; the server stays the
 * authority.
 */

import {
  ACCESS_DESCRIPTION_MAX_LENGTH,
  ACCESS_FEATURES,
  ACCESS_GROUP_NAME_MAX_LENGTH,
  ACCESS_GROUP_NAME_PATTERN,
  ACCESS_IMPORT_MAX_BYTES,
  ACCESS_LABEL_MAX_LENGTH,
  BUILTIN_AGENT_IDS,
  type AccessAuditAction,
  type AccessAuditEntry,
  type AccessExport,
  type AccessExportRole,
  type AccessFeature,
  type AccessImportRoleChange,
  type AccessPolicyData,
  type AccessRoleKind,
  type AccessRoleNotice,
  type AccessStatusResponse,
  type AgentSource,
} from '@polder-ai/shared-types';

import { type I18nParam, type I18nText, i18nText, isI18nText } from '../../i18n/i18n-text';
import type { AgentRegistry, TranslateFn } from '../../services/access.util';

// ------------------------------------------------------------------ labels

/** Renders `text` (nested I18nText parameters first) with a translate function. */
export function renderText(tr: TranslateFn, text: I18nText): string {
  const params: Record<string, unknown> = {};
  for (const [name, value] of Object.entries(text.params ?? {})) {
    params[name] = isI18nText(value as I18nParam) ? renderText(tr, value as I18nText) : value;
  }
  return tr(text.key, params);
}

/** A value that is data, not a translation (a group name, a role label), as an I18nText. */
export function rawText(value: string | number): I18nText {
  return i18nText('admin.common.raw', { value });
}

/** The agents this app has its own name for (`common.sources.*`). */
const KNOWN_SOURCES: readonly string[] = BUILTIN_AGENT_IDS;

/** A registry agent's display name, or the id when the registry does not list it (any more). */
function displayName(source: string, agents?: AgentRegistry): string {
  return agents?.find((a) => a.id === source)?.displayName ?? source;
}

/**
 * A source's name: this app's text for a built-in agent, else the display
 * name from `agents` (the registry, ADR 0025); an agent that is no longer
 * known keeps its raw name.
 */
export function sourceText(source: string, agents?: AgentRegistry): I18nText {
  return KNOWN_SOURCES.includes(source)
    ? i18nText(`common.sources.${source}`)
    : rawText(displayName(source, agents));
}

/** A source's name as a string. */
export function sourceLabel(tr: TranslateFn, source: string, agents?: AgentRegistry): string {
  return KNOWN_SOURCES.includes(source)
    ? tr(`common.sources.${source}`)
    : displayName(source, agents);
}

/**
 * A source's name on a role form checkbox: sourceLabel(), and for an agent
 * that is not built in its id as well ("Team wiki (team-wiki)"), so a
 * manifest's display name alone never decides what an admin grants.
 */
export function sourceOptionLabel(tr: TranslateFn, source: string, agents?: AgentRegistry): string {
  const label = sourceLabel(tr, source, agents);
  return KNOWN_SOURCES.includes(source) || label === source ? label : `${label} (${source})`;
}

/** Feature names in the form, the diff and the preview. */
export function featureLabel(tr: TranslateFn, feature: AccessFeature): string {
  return tr(`admin.features.${feature}`);
}

/**
 * A role's name as shown. The system roles are named by their kind, whatever
 * label the API stored for them; a custom role has the label an admin gave it.
 */
export function roleName(tr: TranslateFn, role: { kind: AccessRoleKind; label: string }): string {
  return role.kind === 'custom' ? role.label : tr(`admin.roleKind.${role.kind}`);
}

/** Translation keys of the audit actions (the API's dotted codes cannot be key segments). */
const AUDIT_ACTION_KEYS: Readonly<Record<AccessAuditAction, string>> = {
  'role.created': 'admin.actions.roleCreated',
  'role.updated': 'admin.actions.roleUpdated',
  'role.deleted': 'admin.actions.roleDeleted',
  'import.applied': 'admin.actions.importApplied',
  seed: 'admin.actions.seed',
};

/** An audit action's name; an action this app does not know keeps its raw code. */
export function auditActionLabel(tr: TranslateFn, action: AccessAuditAction): string {
  const key = (AUDIT_ACTION_KEYS as Readonly<Record<string, string | undefined>>)[action];
  return key ? tr(key) : action;
}

// ------------------------------------------------------ blocking form rules

/** What the rules need besides the value itself. */
export interface RoleRuleContext {
  status: Pick<AccessStatusResponse, 'roleGroupPrefixes' | 'requiredGroup' | 'adminGroup'>;
  /** Every other role (not the one being edited), for the uniqueness rules. */
  others: readonly { kind: AccessRoleKind; groupName: string | null; label: string }[];
}

function sameName(a: string | null | undefined, b: string | null | undefined): boolean {
  return !!a && !!b && a.trim().toLowerCase() === b.trim().toLowerCase();
}

/** Prefixes as the hint and the message name them: "grp- or team-". */
export function prefixList(prefixes: readonly string[]): I18nText {
  if (prefixes.length <= 1) return rawText(prefixes.join(''));
  return i18nText('admin.rules.prefixOr', {
    head: prefixes.slice(0, -1).join(', '),
    last: prefixes[prefixes.length - 1] ?? '',
  });
}

/** A custom role's identity-provider group; null when it passes. Compared trimmed and case-insensitively. */
export function groupNameError(value: string, ctx: RoleRuleContext): I18nText | null {
  const name = value.trim();
  if (!name) return i18nText('admin.rules.groupRequired');
  if (name.length > ACCESS_GROUP_NAME_MAX_LENGTH) {
    return i18nText('admin.rules.groupTooLong', { max: ACCESS_GROUP_NAME_MAX_LENGTH });
  }
  if (!ACCESS_GROUP_NAME_PATTERN.test(name)) return i18nText('admin.rules.groupPattern');
  const prefixes = ctx.status.roleGroupPrefixes;
  if (!prefixes.some((p) => name.toLowerCase().startsWith(p.toLowerCase()))) {
    return i18nText('admin.rules.groupPrefix', { prefixes: prefixList(prefixes) });
  }
  if (sameName(name, ctx.status.requiredGroup)) {
    return i18nText('admin.rules.groupIsBase', { group: ctx.status.requiredGroup ?? '' });
  }
  if (sameName(name, ctx.status.adminGroup)) {
    return i18nText('admin.rules.groupIsAdmin', { group: ctx.status.adminGroup ?? '' });
  }
  const taken = ctx.others.find((r) => r.kind === 'custom' && sameName(r.groupName, name));
  if (taken) return i18nText('admin.rules.groupTaken', { group: taken.groupName ?? '' });
  return null;
}

export function labelError(value: string, ctx: RoleRuleContext): I18nText | null {
  const label = value.trim();
  if (!label) return i18nText('admin.rules.labelRequired');
  if (label.length > ACCESS_LABEL_MAX_LENGTH) {
    return i18nText('admin.rules.labelTooLong', { max: ACCESS_LABEL_MAX_LENGTH });
  }
  if (ctx.others.some((r) => sameName(r.label, label))) return i18nText('admin.rules.labelTaken');
  return null;
}

export function descriptionError(value: string): I18nText | null {
  return value.trim().length > ACCESS_DESCRIPTION_MAX_LENGTH
    ? i18nText('admin.rules.descriptionTooLong', { max: ACCESS_DESCRIPTION_MAX_LENGTH })
    : null;
}

/**
 * Only configured agents, and at least one of them while local chat is on.
 * As the API (access-role.rules.ts): a source the stored role already holds
 * may stay while its agent is not configured, but it cannot be added, and it
 * does not count for local chat. `stored` is the stored role's sources (none
 * for a new role).
 */
export function sourcesError(
  sources: readonly string[],
  localChat: boolean,
  agents: readonly AgentSource[],
  registry?: AgentRegistry,
  stored: readonly string[] = [],
): I18nText | null {
  const configured = (s: string): boolean => (agents as readonly string[]).includes(s);
  const unknown = sources.find((s) => !configured(s) && !stored.includes(s));
  if (unknown) {
    return i18nText('admin.rules.sourceUnknown', { source: sourceText(unknown, registry) });
  }
  if (localChat && !sources.some(configured)) return i18nText('admin.rules.sourcesRequired');
  return null;
}

// ------------------------------------------------------------ save notices

/** A notice after a save or an import, as the admin reads it. */
export function noticeText(notice: AccessRoleNotice): I18nText {
  switch (notice.code) {
    case 'relogin_required': {
      const text = i18nText('admin.notice.reloginRequired');
      return notice.roleLabel
        ? i18nText('admin.notice.withRole', { role: rawText(notice.roleLabel), notice: text })
        : text;
    }
  }
}

// ---------------------------------------------------------- diff formatter

/** The fields of a role the diff looks at: AccessRole and AccessExportRole both fit. */
export type RoleShape = Pick<
  AccessExportRole,
  'kind' | 'groupName' | 'label' | 'description' | 'enabled' | 'sources' | 'features'
>;

const onOff = (tr: TranslateFn, on: boolean): string => tr(on ? 'admin.diff.on' : 'admin.diff.off');
const yesNo = (tr: TranslateFn, yes: boolean): string => tr(yes ? 'common.yes' : 'common.no');

/** "Field: value". */
function field(tr: TranslateFn, name: string, value: string): string {
  return tr('admin.diff.line', { field: tr(`admin.diff.${name}`), value });
}

/** "Field: value" for a feature, whose name is the field. */
function featureLine(tr: TranslateFn, feature: AccessFeature, value: string): string {
  return tr('admin.diff.line', { field: featureLabel(tr, feature), value });
}

/** "before → after". */
function change(tr: TranslateFn, before: string, after: string): string {
  return tr('admin.diff.change', { before, after });
}

function clip(text: string, max = 60): string {
  return text.length > max ? `${text.slice(0, max - 1)}…` : text;
}

function quoted(tr: TranslateFn, text: string): string {
  return text ? `"${clip(text)}"` : tr('admin.diff.empty');
}

/**
 * Sources in registry order (`agents`; without it, the built-in agents in
 * BUILTIN_AGENT_IDS order), agents the registry does not list after them.
 */
function orderedSources(sources: readonly string[], agents?: AgentRegistry): string[] {
  const order: readonly string[] = agents ? agents.map((a) => a.id) : KNOWN_SOURCES;
  const known = order.filter((s) => sources.includes(s));
  return [...known, ...sources.filter((s) => !order.includes(s))];
}

function sourcesText(
  tr: TranslateFn,
  sources: readonly string[] | 'all',
  agents?: AgentRegistry,
): string {
  if (sources === 'all') return tr('admin.diff.all');
  return sources.length > 0
    ? orderedSources(sources, agents)
        .map((s) => sourceLabel(tr, s, agents))
        .join(', ')
    : tr('admin.diff.none');
}

/** A role in a few lines: what a created, seeded or deleted role held. */
export function describeRole(role: RoleShape, tr: TranslateFn, agents?: AgentRegistry): string[] {
  const lines: string[] = [];
  if (role.groupName) lines.push(field(tr, 'group', role.groupName));
  lines.push(field(tr, 'label', role.label));
  if (role.description) lines.push(field(tr, 'description', quoted(tr, role.description)));
  if (!role.enabled) lines.push(field(tr, 'active', tr('common.no')));
  lines.push(field(tr, 'sources', sourcesText(tr, role.sources, agents)));
  const features = ACCESS_FEATURES.filter((f) => role.features[f]).map((f) => featureLabel(tr, f));
  lines.push(
    field(tr, 'features', features.length > 0 ? features.join(', ') : tr('admin.diff.none')),
  );
  return lines;
}

/** Per field what changed between two versions of a role; [] when nothing did. */
export function diffRoles(
  before: RoleShape,
  after: RoleShape,
  tr: TranslateFn,
  agents?: AgentRegistry,
): string[] {
  const lines: string[] = [];
  if ((before.groupName ?? '') !== (after.groupName ?? '')) {
    lines.push(field(tr, 'group', change(tr, before.groupName || '—', after.groupName || '—')));
  }
  if (before.label !== after.label)
    lines.push(field(tr, 'label', change(tr, before.label, after.label)));
  if (before.description !== after.description) {
    lines.push(
      field(
        tr,
        'description',
        change(tr, quoted(tr, before.description), quoted(tr, after.description)),
      ),
    );
  }
  if (before.enabled !== after.enabled) {
    lines.push(
      field(tr, 'active', change(tr, yesNo(tr, before.enabled), yesNo(tr, after.enabled))),
    );
  }

  if (before.sources === 'all' || after.sources === 'all') {
    if (before.sources !== after.sources) {
      lines.push(
        field(
          tr,
          'sources',
          change(
            tr,
            sourcesText(tr, before.sources, agents),
            sourcesText(tr, after.sources, agents),
          ),
        ),
      );
    }
  } else {
    const was = before.sources;
    const now = after.sources;
    const added = orderedSources(
      now.filter((s) => !was.includes(s)),
      agents,
    ).map((s) => `+ ${sourceLabel(tr, s, agents)}`);
    const removed = orderedSources(
      was.filter((s) => !now.includes(s)),
      agents,
    ).map((s) => `− ${sourceLabel(tr, s, agents)}`);
    if (added.length + removed.length > 0)
      lines.push(field(tr, 'sources', [...added, ...removed].join(', ')));
  }

  for (const f of ACCESS_FEATURES) {
    if (before.features[f] !== after.features[f]) {
      lines.push(
        featureLine(tr, f, change(tr, onOff(tr, before.features[f]), onOff(tr, after.features[f]))),
      );
    }
  }
  return lines;
}

/** The lines under one audit row. */
export function auditLines(
  entry: AccessAuditEntry,
  tr: TranslateFn,
  agents?: AgentRegistry,
): string[] {
  switch (entry.targetType) {
    case 'role': {
      const { before, after } = entry;
      if (before && after) {
        const lines = diffRoles(before, after, tr, agents);
        return lines.length > 0 ? lines : [tr('admin.common.noChange')];
      }
      const role = after ?? before;
      return role ? describeRole(role, tr, agents) : [];
    }
    case 'import':
      return policyDiff(entry.before, entry.after, tr, agents);
  }
}

/** System roles match on kind, custom roles on their group (case-insensitive), as the import does. */
function policyRoleKey(role: RoleShape): string {
  return role.kind === 'custom'
    ? `custom:${(role.groupName ?? '').trim().toLowerCase()}`
    : role.kind;
}

/** What an applied import changed in the whole policy. */
export function policyDiff(
  before: AccessPolicyData,
  after: AccessPolicyData,
  tr: TranslateFn,
  agents?: AgentRegistry,
): string[] {
  const lines: string[] = [];
  const old = new Map(before.roles.map((r) => [policyRoleKey(r), r]));
  const cur = new Set(after.roles.map(policyRoleKey));
  for (const role of after.roles) {
    const prev = old.get(policyRoleKey(role));
    const label = roleName(tr, role);
    if (!prev) {
      lines.push(tr('admin.diff.roleAdded', { label }));
      continue;
    }
    for (const line of diffRoles(prev, role, tr, agents))
      lines.push(tr('admin.diff.roleLine', { label, line }));
  }
  for (const role of before.roles) {
    if (!cur.has(policyRoleKey(role)))
      lines.push(tr('admin.diff.roleRemoved', { label: roleName(tr, role) }));
  }
  return lines.length > 0 ? lines : [tr('admin.common.noChange')];
}

/** The lines under one role of an import dry run. */
export function importChangeLines(
  change: AccessImportRoleChange,
  tr: TranslateFn,
  agents?: AgentRegistry,
): string[] {
  if (change.before && change.after) return diffRoles(change.before, change.after, tr, agents);
  const role = change.after ?? change.before;
  return role ? describeRole(role, tr, agents) : [];
}

// ------------------------------------------------------------------- audit

/** Who made an audit row: the username, or "system" for the seed. */
export function auditActor(
  entry: Pick<AccessAuditEntry, 'actorName' | 'actorSub'>,
  tr: TranslateFn,
): string {
  if (entry.actorName) return entry.actorName;
  return entry.actorSub === 'system' ? tr('admin.common.systemActor') : entry.actorSub;
}

/** What an audit row is about. */
export function auditTarget(entry: AccessAuditEntry, tr: TranslateFn): string {
  if (entry.targetType === 'import') return entry.targetLabel || tr('admin.common.wholePolicy');
  return entry.targetLabel || entry.targetId;
}

/**
 * An epoch-ms moment as "29-09-2026 14:03:12" in `timeZone`; the browser's
 * own zone when none is given. The layout is fixed (day-month-year, 24 hours)
 * so it reads the same in every language; the locale only supplies digits.
 */
export function formatAuditTime(ms: number, timeZone?: string): string {
  const format = (zone: string | undefined): string => {
    const parts = new Intl.DateTimeFormat('en-GB', {
      timeZone: zone,
      day: '2-digit',
      month: '2-digit',
      year: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
      hourCycle: 'h23',
    }).formatToParts(ms);
    const part = (type: Intl.DateTimeFormatPartTypes): string =>
      parts.find((p) => p.type === type)?.value ?? '';
    return `${part('day')}-${part('month')}-${part('year')} ${part('hour')}:${part('minute')}:${part('second')}`;
  };
  try {
    return format(timeZone);
  } catch {
    // An unknown zone name: rather the browser's zone than no time at all.
    return format(undefined);
  }
}

// ---------------------------------------------------------- export/import

/** The import limit in KB, for the texts. */
export const IMPORT_MAX_KB = Math.round(ACCESS_IMPORT_MAX_BYTES / 1024);

/** The export's file name: polder-roles-<date of the export>.json (a file name, not UI text). */
export function exportFileName(exportedAt: string): string {
  const day = /^\d{4}-\d{2}-\d{2}/.exec(exportedAt)?.[0];
  return day ? `polder-roles-${day}.json` : 'polder-roles.json';
}

/** Hands `data` to the browser as a JSON download. */
export function downloadJson(fileName: string, data: unknown, doc: Document = document): void {
  const blob = new Blob([`${JSON.stringify(data, null, 2)}\n`], { type: 'application/json' });
  const url = URL.createObjectURL(blob);
  const link = doc.createElement('a');
  link.href = url;
  link.download = fileName;
  link.rel = 'noopener';
  link.style.display = 'none';
  doc.body.appendChild(link);
  link.click();
  link.remove();
  // After the click has handed the file over.
  setTimeout(() => URL.revokeObjectURL(url));
}

/**
 * A chosen import file as an export, or the reason it cannot be one. The
 * server checks the schema strictly; this only catches what cannot be sent:
 * no JSON, no object, or a request above the import limit.
 */
export function parseImportText(text: string): { data: AccessExport } | { error: I18nText } {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch {
    return { error: i18nText('admin.import.notJson') };
  }
  if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)) {
    return { error: i18nText('admin.import.notExport') };
  }
  const data = parsed as AccessExport;
  const bytes = new TextEncoder().encode(JSON.stringify({ dryRun: true, data })).length;
  if (bytes > ACCESS_IMPORT_MAX_BYTES) {
    return { error: i18nText('admin.import.tooLarge', { maxKb: IMPORT_MAX_KB }) };
  }
  return { data };
}
