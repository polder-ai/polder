/**
 * The `guards` section of polder.yaml (#284, ADR 0028): its shape, the values it accepts and its
 * defaults. configuration.ts validates it. The defaults change nothing a reader can see: they log
 * suspicious text and remove characters that no font shows.
 */

/** `log`: a warning with the request id, the snippet id and the rule names. `off`: no check. */
export const INJECTION_MODES = ['log', 'off'] as const;
export type InjectionMode = (typeof INJECTION_MODES)[number];

/** The kinds of personal data `guards.pii.redact` can name. */
export const PII_KINDS = ['bsn', 'iban', 'email', 'phone'] as const;
export type PiiKind = (typeof PII_KINDS)[number];

export interface GuardsConfig {
  injection: {
    /** What happens with a snippet that looks like a prompt injection. Never changes it. */
    mode: InjectionMode;
  };
  /** Remove Unicode tag characters, which are invisible, from what the agents return. */
  stripHiddenText: boolean;
  pii: {
    /** The kinds replaced with a placeholder before anything else sees the snippet; [] is off. */
    redact: PiiKind[];
  };
}

export const DEFAULT_GUARDS: Readonly<GuardsConfig> = {
  injection: { mode: 'log' },
  stripHiddenText: true,
  pii: { redact: [] },
};
