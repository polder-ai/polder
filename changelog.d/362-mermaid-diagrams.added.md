- Questions about a Mermaid diagram in a Markdown source find the whole diagram: the filesystem
  agent keeps a closed `mermaid` block in one chunk, up to `embeddings.chunk_diagram_max_chars`
  (6000 characters), so the first index run after the update rebuilds every shard, embedding
  only the chunks that changed. The chat draws a Mermaid block in an answer as a diagram, with the
  code behind **Show code**; the library ships with the web app, loads only when an answer holds
  a diagram, and its output is sanitized. A diagram takes the web app's colors: the light or dark
  theme and the brand colors from Administration → Settings, on the chat's own background, and
  switching either redraws it; colors a diagram sets with `classDef`, `style`, or `linkStyle` win,
  and its own theme settings are ignored. Diagrams in a PDF or an image are still not read
  (#362, [Diagrams in answers](docs/diagrams.md)).
