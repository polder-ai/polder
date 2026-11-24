/**
 * DI tokens for the documents module.
 */

export const DOCUMENT_TOOLS_CONFIG = Symbol('DOCUMENT_TOOLS_CONFIG');

/**
 * The credential for the document-tools service (#120): a `DocumentToolsAuth`, or null when
 * run-all handed the gateway no usable token.
 */
export const DOCUMENT_TOOLS_AUTH = Symbol('DOCUMENT_TOOLS_AUTH');

/**
 * The `Authorization` value for the document-tools service. The token lives only in the
 * closure of `header()`, so `util.inspect`, `console.log` and `JSON.stringify` never show it.
 */
export interface DocumentToolsAuth {
  /** `Bearer <token>`. */
  header(): string;
}
