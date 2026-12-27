- Confluence: an export in the `exports` folder no longer removes or puts back pages that the REST
  sync stored later. An export from before the last sync of its space is skipped, and an unchanged
  XML export is no longer read again on every run.
- Confluence: attachments and images that were removed from a page, or replaced, leave the search
  index with the next export. A page is also indexed again when only its title, labels, or place in
  the page tree changed.
- The Confluence REST sync now reads more than 250 spaces, and one failing space no longer stops the
  others. A space given with `--space` or in `spaces.known` that cannot be found is reported as
  failed, unless a known space has pages from an export. A page that no longer exists is removed
  instead of failing the space on every sync, and after an upgrade that reads pages in a new way one
  sync reads all of them again.
