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
- The Confluence REST sync removes the pages it stored that were deleted in Confluence; before, they
  stayed searchable until the next export. Pages from an export stay until a newer export, because
  the account of the sync may not see them. When a list is incomplete, or more than a quarter of the
  synced pages of a space (and more than 10) would go at once, nothing is removed and the space is
  reported as failed (`api.max_removed_share`, `api.max_removed_pages`). The sync also no longer depends on an undocumented request parameter
  to find the changed pages: it compares the list of all pages with what it has, and fetches the
  difference.
