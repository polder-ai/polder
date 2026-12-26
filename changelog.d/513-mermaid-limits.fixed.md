- A short Mermaid block can no longer freeze the chat. A diagram that would take long to lay out
  stays code (see [Size limits](docs/diagrams.md#size-limits)), and a diagram's own settings
  (`%%{init}%%` or front matter), which could cause it too, are ignored (#513).
- A diagram with a link to a web page (`click B "https://…"`) is drawn instead of staying code, and
  one with a relative link no longer has a misplaced node. Nothing in it can be clicked (#513).
- When the drawing library does not load, a line below the code block says that reloading the page
  helps (#513).
- Animated arrows in a diagram stand still when the system asks for reduced motion (#513).
- The check on what a diagram may load reads the source as Mermaid does (#513).
