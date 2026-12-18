- The doctor report of the status icon's "Run doctor" is now redacted like the diagnostics
  report: the home folder, user name, keys, e-mail addresses, and URL query strings are masked
  before it is written, and its output never touches the disk unredacted (#283).
- Both reports, and run-all's last-error lines, now also mask network servers and shares
  (`\\<host>\<share>`), servers in connection errors (`host='<host>'`), the query of a path
  without a scheme, document file names, other accounts' folders whose name holds a space, and
  the organization in a business OneDrive folder; a log line that names a document file is left
  out. Each report starts with a reminder to read it before sharing, and a report is written to
  a new file that replaces the old one, never through a link (#283).
