- Calculations over a project's documents: choose **Calculate** in the chat's "+" menu to get the
  average, total, lowest, highest or change of a value across every document, computed in code,
  with a cited value per document and the documents that gave none, and why (#319). This is a
  first version, and every answer says so: not every layout can be read yet, and calculating over
  only some of the periods is not possible. On by default; an administrator can turn it off with
  `projects.calculation.enabled: false` in the filesystem agent's configuration. See
  [Projects](docs/projects.md#calculations).
