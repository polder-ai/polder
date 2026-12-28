/**
 * DI tokens for the gateway module.
 *
 * AGENT_CLIENTS holds one search client per enabled agent (ADR 0025), keyed by agent id, which
 * keeps the fan-out trivial to drive in unit tests with a Map of fakes.
 *
 * SOURCE_WAIT holds `api.sources` (#537): how long a question waits for a slow source.
 */

export const AGENT_CLIENTS = Symbol('AGENT_CLIENTS');
export const SOURCE_WAIT = Symbol('SOURCE_WAIT');
