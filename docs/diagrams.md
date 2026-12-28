# Diagrams in answers

Polder can answer a question about a diagram when the diagram is text: a
[Mermaid](https://mermaid.js.org/) block in a Markdown file, a Confluence page, or a Jira issue,
such as an `erDiagram` of database tables or a `flowchart` of a process. When an answer contains a Mermaid block, the chat draws it.
Both work offline: the drawing library ships with Polder, and a diagram that would make the
browser load an image, a link, or a style from a URL is left as code (see
[Diagrams in the chat](#diagrams-in-the-chat)).

## Ask about a diagram in your documents

Write the diagram in a Markdown (`.md`) file as a fenced block:

````markdown
```mermaid
erDiagram
    CUSTOMER ||--o{ ORDER : places
    ORDER ||--|{ ORDER_LINE : contains
```
````

When the filesystem agent indexes the file, the whole block, from the opening to the closing
fence, goes into one chunk (#362). A question such as "show the tables of the order database and
how they relate" then finds all of the diagram, not one piece of it, and the answer cites the file.
This works for files in the indexed folders, in a [project](projects.md), and in a
[chat](chat-files.md).

### In Confluence and Jira

A diagram on a Confluence page or in a Jira issue is found in the same way, when its Mermaid text
stands in a code block (#462):

| Source | Where the agent looks |
|---|---|
| Confluence | A code or `noformat` macro, and a Mermaid macro that keeps the text in the page |
| Jira | The description and the comments: `{code:mermaid}`, `{code}`, `{noformat}`, `{mermaid}`, or a Markdown fence |

Set the language of the block to `mermaid` where you can. Without it, the agent takes a block as a
diagram when its first line can only start one, such as `flowchart TD` or `erDiagram`. The text is
indexed as written. Not read are a Confluence app that keeps its diagrams in an attachment, a page
from an HTML export, and a diagram in a custom field of an issue.

An index from before 0.2.0 gets these diagrams when the next indexing run reads the export files
again, so they must still be in the exports folder. Confluence pages that came through the REST API
get them at the first sync after the update, which reads every page once.

### Long diagrams

A block longer than `embeddings.chunk_diagram_max_chars` (6000 characters by default) is split
like any other text, because one chunk that long would be cut anyway: by the answer's budget per
source (`fusion.token_budget_per_source`, 2000 tokens by default) and by the embedding model's
input window. `0` turns the feature off. Each agent has this setting in its own configuration.
After you change it, rebuild that agent's index (see [Known issues](known-issues.md#indexing)).

Search matches a diagram on its first lines, roughly the first 1500 characters (the embedding
model's input window, `embeddings.max_seq_length`). Entity and node names near the top help a
question find it.

## Diagrams in the chat

A `mermaid` block in an answer is drawn as a diagram once the block is complete; while the answer
is still being written, it shows as code. **Show code** under the diagram opens the Mermaid text.
A block that Mermaid cannot read stays a code block, as does one that is too large (see
[Size limits](#size-limits)). When the drawing library itself does not load, for example after a
network failure or an update of Polder, the block stays code and a line below it says that
reloading the page helps.

A diagram takes the web app's colors: the light or dark theme, and the brand colors set in
**Administration → Settings**. Nodes get a soft tint of the primary color, notes one of the
secondary color, and the diagram sits on the chat's own background. Switching the theme or saving
new brand colors redraws the diagrams on screen. Colors a diagram sets itself with `classDef`,
`style`, or `linkStyle` still win. Settings in its own `%%{init}%%` or front matter are ignored, the
theme among them; only the title and the `gitGraph` settings in front matter count. Text on a node,
note, or edge label keeps a contrast of at least 4.5:1 (WCAG 2.2 AA); where a derived color pair
would miss that, the diagram uses plain greys.

The text of a diagram comes from your documents and from the model, so the chat treats it as
untrusted:

- A link in a flowchart, class, sequence, or gantt diagram (`click B "https://…"`,
  `link B "/orders"`) is left out: the diagram is drawn, and nothing in it can be clicked. **Show
  code** still shows the link.
- Mermaid runs in its strict mode: no links, click handlers, or HTML in labels. A diagram cannot
  switch that off with its own settings (`%%{init}%%` or front matter).
- Some Mermaid syntax makes the browser load a URL while the diagram is laid out, before it can be
  cleaned: an image node (`A@{ img: "…" }`), an icon in a sequence diagram's `properties`, CSS in
  `style`, `classDef`, or `linkStyle` lines and in C4 `Update…Style` calls, and an HTML image in a
  label with a formula (`$$…$$`). The chat checks the text first and leaves such a block as code:
  shape data with an `img` key or a URL; any other URL in a `click`, `href`, `link`, or `links`
  line; `properties` and `details` of an actor in a sequence diagram; `url(…)` and `image-set(`
  anywhere; another CSS image function or a backslash in a style line or front matter; and an HTML
  tag with an attribute such as `src` or `background`. Mermaid never sees it. Mermaid gets exactly
  the text that was checked: comments and `%%{…}%%` directives are taken out first.
- The drawing is cleaned before it is shown: no scripts, event handlers, links, embedded HTML,
  images, or references to anything outside the diagram. A style or attribute whose CSS could
  load something (a `url()` to anything but the diagram itself, `image-set()` and the other image
  functions, `@import`, or a CSS escape) is removed whole. Its styles cannot reach the rest of the
  page.
- The web app's Content-Security-Policy blocks images and fonts from other sites as a last layer.

With the system setting for reduced motion on, animated arrows stand still. An animation or
transition that a diagram sets itself in a `style` or `linkStyle` line is removed for everyone.

Mermaid's optional ELK layout is not included: a `flowchart-elk` stays a code block, and
`layout: elk` is ignored.

### Size limits

Drawing runs in the page itself and cannot be interrupted, so a diagram that would hold the page
stays code. A diagram is drawn up to:

| Diagram | Limit |
|---|---|
| Every diagram | 20,000 characters, 300 statements (lines, `;`, and `&`), and 2,000 characters in one line or label |
| Flowchart | 400 statements and 300 edges |
| Sequence, gantt, Git graph, C4 | 600 statements |
| Class | 650 statements, 150 relations, 250 classes, and 1,000 characters in one line or label |
| ER | 850 statements, 200 relations, and 1,000 different names |
| State | 300 statements, 300 transitions, and 800 different names |
| Block | 200 blocks, counting the cells of `space:n`, and 10 nested or grouped `block`s |
| Timeline, requirement | 8,000 characters, and 500 in one line or label |
| Architecture | 100 statements |
| Venn | 30 statements |
| Gantt with `excludes` | 30,000 days in all tasks together, and no `until` |

In a gantt with `excludes`, a task that ends on a date in another format than `YYYY-MM-DD` counts for
all the years the diagram spans, and its dates need a year of four digits.

Split a larger diagram into parts. YAML aliases (`*name`) in front matter or shape data keep a
diagram as code too.

## Not supported

- **Diagrams in a PDF or an image.** Polder reads the text layer of a PDF. A diagram drawn as an
  image has no text, and a vector drawing gives at most loose labels without the lines between
  them. Reading those needs OCR or a vision model and is out of scope for now. When the PDF was
  made from a Markdown file, add that Markdown file next to it: there the diagram is text.
- **A diagram in an attachment of a Confluence page.** The text of a Word or PDF attachment has no
  Mermaid block, unless someone typed the fences in it.
