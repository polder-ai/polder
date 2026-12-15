/**
 * Stand-in for `elkjs/lib/elk.bundled.js` (#362).
 *
 * Mermaid's optional ELK layout chunk has a static `import ELK from "elkjs/lib/elk.bundled.js"`.
 * The real elkjs is not shipped (1.5 MB, EPL-2.0 OR GPL-3.0-or-later): pnpm-workspace.yaml
 * overrides `elkjs` with this package, so the bundler resolves the specifier here. Leaving it
 * external left a bare specifier in a chunk, which the browser cannot resolve and which broke
 * every flowchart and ER diagram. A diagram that asks for the ELK layout (`flowchart-elk`,
 * `layout: elk`) reaches `layout()`, which rejects, so it stays a code block. The default layouts
 * never call it.
 */

/** The part of elkjs that mermaid uses: `new ELK().layout(graph)`. */
export default class ELK {
  layout() {
    return Promise.reject(
      new Error('The ELK layout is not available in this build; the diagram stays code.'),
    );
  }
}
