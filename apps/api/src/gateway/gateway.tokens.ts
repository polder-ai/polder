/**
 * DI tokens for the gateway module.
 *
 * AGENT_CLIENTS holds one search client per enabled agent (ADR 0025), keyed by agent id, which
 * keeps the fan-out trivial to drive in unit tests with a Map of fakes.
 */

export const AGENT_CLIENTS = Symbol('AGENT_CLIENTS');
