/**
 * Agent-managed scheduled jobs (`pulse_jobs` tool, POST /internal/agent-jobs).
 *
 * An Agent lists its own jobs and adds, edits, enables, disables or deletes
 * the ones it may manage, without PULSE writing cron-jobs.json, registering
 * the execution permission or reloading by hand. The caller is the Harness
 * owner of the conversation whose signed request Relay verified
 * (agent-jobs-auth.ts), and the session the core identity names must be that
 * conversation's native session; every rule below is enforced here, whatever
 * the caller sends:
 *
 * - only jobs whose `owner` is the caller; ids start with `<owner>-`;
 * - the platform families (`-collab-inbox`, `-collab-deliver`, `-pr-review-*`)
 *   are never touched;
 * - add, edit, enable and delete only jobs this module created (`managedBy: 'agent'`);
 *   any other own job may only be disabled (e.g. retire a heartbeat), never
 *   re-enabled, so a pause PULSE or the human decided stays in force;
 * - at most MAX_AGENT_JOBS managed jobs per owner, each at most hourly
 *   (a single minute in the cron expression), batch runs at most an hour;
 * - a one-time job (`schedule.at`) names a moment still ahead; once that moment
 *   has passed it is edited only with a new moment and never re-enabled as is;
 * - a wake job (`wake.workItemId`) reuses the owner's collaboration-inbox gate
 *   and reminder target; a batch job runs in the owner's own workspace and may
 *   name a top-level `wi`, the WorkItem its runs' usage is booked to.
 *
 * Every change writes cron-jobs.json and its automation-control entry, then
 * reloads the scheduler. Node-placement mode and a held maintenance barrier
 * refuse every change.
 */
import { lstatSync, readFileSync, renameSync, unlinkSync, writeFileSync } from 'node:fs';
import { dirname, isAbsolute, join, normalize } from 'node:path';
import { validate as cronValidate } from 'node-cron';
import { writeCronJobsConfig } from './runtime-artifact-receipt.js';
import { calendarMinute, loadJobs, scheduleZoneProblem, validScheduleAt, validScheduleZone } from './scheduler.js';
import { readCronJobsState, resolveCronJobsStatePath } from './job-store.js';
import type { ScheduledJob } from './types.js';

export const AGENT_JOBS_SCHEMA = 'pulse.agent_jobs/v1';
export const MAX_AGENT_JOBS = 8;
export const MAX_BATCH_TIMEOUT = 3600;
const PROTECTED = /-(collab-inbox|collab-deliver|pr-review-[a-z]+)$/;
const ID = /^[a-z0-9][a-z0-9-]{0,62}$/;
const WI = /^wi_\d{8}_\d{3}$/;
const ACTIONS = new Set(['list', 'add', 'edit', 'enable', 'disable', 'delete']);

export interface AgentJobRequest {
  actor: string;
  /** The core identity's session reference and surface of the calling conversation. */
  session?: string;
  surface?: string;
  action: string;
  job_id?: string;
  /** add / edit */
  name?: string;
  schedule?: { expr?: unknown; at?: unknown; tz?: unknown };
  prompt?: unknown;
  wake?: { workItemId?: unknown };
  inject_file?: unknown;
  timeout?: unknown;
  /** Batch jobs: absent keeps the job's WI, "none" clears it, a WI id sets it. */
  wi?: unknown;
}

export interface AgentJobsDeps {
  cronJobsPath: string;
  /** Scheduler run state; unset = the scheduler's own path for `cronJobsPath`. */
  statePath?: string;
  controlPath: string;
  /** The owner's own workspace, from the agent configuration. */
  workspaceFor(owner: string): string | undefined;
  reload(): void;
  /** A conversation this Relay hosts for `actor` with that session reference. */
  hosted(actor: string, session: string, surface: string): boolean;
  /** A reason to refuse every change now (maintenance barrier, placement mode). */
  refusal(): string | undefined;
  now?: () => Date;
}

export class AgentJobError extends Error {}

interface CronDocument { version?: number; jobs: Array<ScheduledJob & Record<string, unknown>> }

function fail(message: string): never { throw new AgentJobError(message); }

function readDocument(path: string): CronDocument {
  const value = JSON.parse(readFileSync(path, 'utf8')) as CronDocument;
  if (!value || !Array.isArray(value.jobs)) fail('cron-jobs.json has no jobs list');
  return value;
}

/** `firedFor(id)`: the moment the scheduler claimed a one-time job's run for, asked only of one-time jobs. */
function summary(job: ScheduledJob & Record<string, unknown>, firedFor: (id: string) => string | undefined) {
  return {
    id: job.id, name: job.name, enabled: job.enabled, schedule: job.schedule,
    // A one-time job that has had its run stays listed and never runs again.
    ...(job.schedule.at !== undefined ? { fired: firedFor(job.id) === job.schedule.at } : {}),
    kind: job.wake ? 'wake' : 'batch', ...(job.wake ? { workItemId: job.wake.workItemId } : {}),
    ...(job.wi ? { wi: job.wi } : {}),
    managed: job.managedBy === 'agent', protected: PROTECTED.test(job.id),
  };
}

/** The wall-clock reading of `instant` in `tz`, as if it were UTC milliseconds. */
function wallClock(instant: number, tz: string): number {
  const parts = Object.fromEntries(new Intl.DateTimeFormat('en-US', { timeZone: tz, hourCycle: 'h23',
    year: 'numeric', month: 'numeric', day: 'numeric', hour: 'numeric', minute: 'numeric',
  }).formatToParts(new Date(instant)).map(part => [part.type, Number(part.value)]));
  return Date.UTC(parts.year!, parts.month! - 1, parts.day!, parts.hour!, parts.minute!);
}

/**
 * The minute `at` names: an ISO instant with Z or offset, or `YYYY-MM-DDTHH:MM`
 * read as wall-clock time in `tz`. Undefined when it is neither, when the day is
 * not on the calendar (both forms share `calendarMinute`, before any zone or
 * rounding), or when that wall-clock minute does not exist in `tz` (a
 * daylight-saving gap).
 */
export function onceInstant(at: string, tz: string): Date | undefined {
  if (validScheduleAt(at)) return new Date(Math.floor(Date.parse(at) / 60_000) * 60_000);
  const local = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::00)?$/.exec(at);
  if (!local) return undefined;
  const [year, month, day, hour, minute] = local.slice(1).map(Number) as [number, number, number, number, number];
  if (!calendarMinute(year, month, day, hour, minute)) return undefined;
  const wanted = Date.UTC(year, month - 1, day, hour, minute);
  let instant = wanted;
  for (let pass = 0; pass < 3; pass++) instant += wanted - wallClock(instant, tz);
  return wallClock(instant, tz) === wanted ? new Date(instant) : undefined;
}

/** A cron schedule at most hourly (one fixed minute), or one moment still ahead; a valid time zone. */
function schedule(value: AgentJobRequest['schedule'], now: Date): ScheduledJob['schedule'] {
  const tz = value?.tz === undefined ? 'Asia/Shanghai' : value.tz;
  if (!validScheduleZone(tz)) fail(scheduleZoneProblem(tz)!);
  if (value?.at !== undefined) {
    if (value.expr !== undefined) fail('schedule takes expr or at, not both');
    const at = typeof value.at === 'string' ? onceInstant(value.at.trim(), tz) : undefined;
    if (!at) fail('schedule.at must be YYYY-MM-DDTHH:MM (read in schedule.tz) or an ISO time with Z or offset');
    if (at.getTime() <= now.getTime()) fail(`schedule.at ${at.toISOString()} has already passed (now ${now.toISOString()})`);
    return { at: at.toISOString(), tz };
  }
  const expr = typeof value?.expr === 'string' ? value.expr.trim() : '';
  const fields = expr.split(/\s+/);
  if (fields.length !== 5 || !cronValidate(expr)) fail('schedule.expr must be a 5-field cron expression');
  if (!/^\d{1,2}$/.test(fields[0]!) || Number(fields[0]) > 59) fail('schedule runs at most hourly: give one fixed minute');
  return { expr, tz };
}

/** A one-time job whose moment has come: it can no longer run as it stands. */
function passed(job: ScheduledJob, now: Date): boolean {
  return job.schedule.at !== undefined && Date.parse(job.schedule.at) <= now.getTime();
}

function prompt(value: unknown): string {
  if (typeof value !== 'string' || !value.trim() || value.length > 4000) fail('prompt must be 1-4000 characters');
  return value;
}

/** The owner's inbox job carries its gate program and its human's chat. */
function inboxOf(jobs: CronDocument['jobs'], owner: string) {
  const inbox = jobs.find(job => job.id === `${owner}-collab-inbox` && job.agent?.gate);
  if (!inbox?.agent.gate) fail(`${owner} has no collaboration-inbox job to take the wake gate and reminder target from`);
  const args = inbox.agent.gate.args ?? [];
  const script = args.find(arg => arg.endsWith('collab-inbox-gate.py'));
  const harness = args[args.indexOf('--harness') + 1];
  if (!script || args.indexOf('--harness') < 0 || !harness) fail(`${owner}-collab-inbox gate is not the inbox gate`);
  return { python: inbox.agent.gate.command, script, harness, delivery: inbox.delivery };
}

function build(request: AgentJobRequest, jobs: CronDocument['jobs'], workspace: string, now: Date,
  previous?: CronDocument['jobs'][number]): CronDocument['jobs'][number] {
  const owner = request.actor;
  const id = request.job_id!;
  // An agent-managed job runs one run at a time; a one-time job never more (`jobConcurrency`).
  if ((request as { maxConcurrent?: unknown }).maxConcurrent !== undefined) fail('maxConcurrent is not taken: an agent-managed job runs one run at a time');
  const name = typeof request.name === 'string' && request.name.trim() ? request.name.trim().slice(0, 80)
    : previous?.name ?? id;
  const wi = request.wake?.workItemId ?? previous?.wake?.workItemId;
  if (request.wi !== undefined && request.wi !== 'none' && (typeof request.wi !== 'string' || !WI.test(request.wi))) {
    fail('wi must be a WI id (wi_YYYYMMDD_NNN) or "none"');
  }
  const base = {
    id, name, enabled: previous?.enabled ?? true, owner, managedBy: 'agent' as const,
    schedule: request.schedule !== undefined ? schedule(request.schedule, now) : previous!.schedule,
  };
  const text = request.prompt !== undefined ? prompt(request.prompt) : previous!.agent.prompt;
  if (wi !== undefined) {
    if (typeof wi !== 'string' || !WI.test(wi)) fail('wake.workItemId must be a WI id');
    if (request.wi !== undefined && request.wi !== 'none') fail('wi is for batch jobs; a wake job names its WI in wake.workItemId');
    const inbox = inboxOf(jobs, owner);
    if (!inbox.delivery?.to && !inbox.delivery?.feishuOpenId) fail(`${owner}-collab-inbox names no chat to remind`);
    return {
      ...base, wake: { workItemId: wi }, convergent: false,
      agent: { workspace, prompt: text, gate: {
        command: inbox.python, timeout: 150, skipExitCode: 3,
        args: ['-I', '-B', inbox.script, 'wake', '--actor', owner, '--wi', wi, '--job', id,
          '--harness', inbox.harness, '--inbox-timeout', '120'],
      } },
      delivery: { mode: 'none',
        ...(inbox.delivery?.to ? { to: inbox.delivery.to } : {}),
        ...(inbox.delivery?.channel ? { channel: inbox.delivery.channel } : {}),
        ...(inbox.delivery?.feishuOpenId ? { feishuOpenId: inbox.delivery.feishuOpenId } : {}) },
    } as CronDocument['jobs'][number];
  }
  const timeout = request.timeout ?? previous?.agent.timeout ?? 1800;
  if (typeof timeout !== 'number' || !Number.isInteger(timeout) || timeout < 60 || timeout > MAX_BATCH_TIMEOUT) {
    fail(`timeout must be 60-${MAX_BATCH_TIMEOUT} seconds`);
  }
  const usage = request.wi === undefined ? previous?.wi : request.wi === 'none' ? undefined : request.wi as string;
  const inject = request.inject_file ?? previous?.agent.inject_file;
  if (inject !== undefined && (typeof inject !== 'string' || isAbsolute(inject)
    || normalize(inject).startsWith('..'))) fail('inject_file must be a path inside the workspace');
  return {
    ...base, ...(usage ? { wi: usage } : {}),
    agent: { workspace, prompt: text, timeout, ...(inject ? { inject_file: inject } : {}) },
    delivery: { mode: 'none' },
  } as CronDocument['jobs'][number];
}

function readControl(path: string) {
  const info = lstatSync(path);
  if (!info.isFile() || info.nlink !== 1) fail('automation-control.json is not a plain file');
  let control: { revision: number; updated_at: string; entries: Record<string, Record<string, unknown>> };
  try { control = JSON.parse(readFileSync(path, 'utf8')); } catch { fail('automation-control.json is not valid JSON'); }
  if (!Number.isInteger(control.revision) || !control.entries || typeof control.entries !== 'object') {
    fail('automation-control.json has no revision or entries');
  }
  return { control, info };
}

function writeControl(path: string, entry: string, owner: string, enabled: boolean | undefined, now: Date): void {
  const { control, info } = readControl(path);
  if (enabled === undefined) delete control.entries[entry];
  else control.entries[entry] = { owner, enabled, decision_ref: `agent:${owner}` };
  control.revision += 1;
  control.updated_at = now.toISOString();
  const temporary = join(dirname(path), `.automation-control.${process.pid}.tmp`);
  writeFileSync(temporary, `${JSON.stringify(control, null, 2)}\n`, { mode: info.mode & 0o777 });
  renameSync(temporary, path);
}

/** The scheduler's own strict load of the candidate, before anything is written. */
function validateCandidate(path: string, document: CronDocument): void {
  const candidate = join(dirname(path), `.agent-jobs-candidate.${process.pid}.json`);
  writeFileSync(candidate, JSON.stringify(document), { mode: 0o600 });
  try {
    loadJobs(candidate, resolveCronJobsStatePath(path), { strict: true });
  } catch (error) {
    fail(`candidate rejected by the scheduler: ${error instanceof Error ? error.message : String(error)}`);
  } finally {
    try { unlinkSync(candidate); } catch { /* already gone */ }
  }
}

export function applyAgentJobs(request: AgentJobRequest, deps: AgentJobsDeps) {
  const owner = request.actor;
  if (typeof owner !== 'string' || !ID.test(owner)) fail('actor is required');
  if (!ACTIONS.has(request.action)) fail(`action must be one of ${[...ACTIONS].join(', ')}`);
  if (typeof request.session !== 'string' || typeof request.surface !== 'string'
    || !deps.hosted(owner, request.session, request.surface)) fail('not a conversation this Relay hosts for that Agent');
  const document = readDocument(deps.cronJobsPath);
  const own = document.jobs.filter(job => job.owner === owner);
  // One read of the run state per answer, only when a one-time job asks: every
  // job of one answer is told from the same snapshot.
  let runState: ReturnType<typeof readCronJobsState> | undefined;
  const firedFor = (id: string): string | undefined =>
    (runState ??= readCronJobsState(deps.statePath ?? resolveCronJobsStatePath(deps.cronJobsPath)))[id]?.onceFiredFor;
  if (request.action === 'list') return { schema: AGENT_JOBS_SCHEMA, jobs: own.map(job => summary(job, firedFor)) };

  const refusal = deps.refusal();
  if (refusal) fail(refusal);
  const id = request.job_id;
  if (typeof id !== 'string' || !ID.test(id) || !id.startsWith(`${owner}-`)) fail(`job_id must start with "${owner}-"`);
  if (PROTECTED.test(id)) fail('platform jobs (collab-inbox, collab-deliver, pr-review) are not agent-managed');
  const index = document.jobs.findIndex(job => job.id === id);
  const current = index >= 0 ? document.jobs[index] : undefined;
  if (current && current.owner !== owner) fail('job belongs to another owner');
  const managed = current?.managedBy === 'agent';
  const now = deps.now?.() ?? new Date();
  let enabled: boolean | undefined;

  if (request.action === 'add') {
    if (current) fail('job already exists; use edit');
    if (own.filter(job => job.managedBy === 'agent').length >= MAX_AGENT_JOBS) fail(`at most ${MAX_AGENT_JOBS} agent-managed jobs`);
    const workspace = deps.workspaceFor(owner) ?? fail(`${owner} has no configured workspace`);
    document.jobs.push(build(request, document.jobs, workspace, now));
    enabled = true;
  } else if (!current) {
    fail('job not found');
  } else if (request.action === 'edit') {
    if (!managed) fail('only agent-managed jobs are edited here');
    if (request.schedule === undefined && passed(current, now)) fail('this one-time job\'s moment has passed; edit it with a new schedule');
    document.jobs[index] = build(request, document.jobs, current.agent.workspace, now, current);
    enabled = document.jobs[index]!.enabled;
  } else if (request.action === 'delete') {
    if (!managed) fail('only agent-managed jobs are deleted; disable this one');
    document.jobs.splice(index, 1);
    enabled = undefined;
  } else {
    enabled = request.action === 'enable';
    if (enabled && !managed) fail('only agent-managed jobs are enabled here; a platform pause stays');
    if (enabled && passed(current, now)) fail('this one-time job\'s moment has passed; edit it with a new schedule');
    document.jobs[index] = { ...current, enabled };
  }
  validateCandidate(deps.cronJobsPath, document);
  readControl(deps.controlPath);  // A broken control file refuses before anything is written.
  const original = { cron: readDocument(deps.cronJobsPath), control: readFileSync(deps.controlPath) };
  try {
    writeCronJobsConfig(deps.cronJobsPath, document, `agent-jobs:${owner}`);
    writeControl(deps.controlPath, `job:${id}`, owner, enabled, now);
    deps.reload();
  } catch (error) {
    // Put both files back; the scheduler's reload replaces nothing when it throws.
    writeCronJobsConfig(deps.cronJobsPath, original.cron, `agent-jobs:${owner}:rollback`);
    writeFileSync(deps.controlPath, original.control);
    fail(`change not applied, configuration restored: ${error instanceof Error ? error.message : String(error)}`);
  }
  const after = document.jobs.find(job => job.id === id);
  return { schema: AGENT_JOBS_SCHEMA, action: request.action, job: after ? summary(after, firedFor) : { id, deleted: true } };
}
