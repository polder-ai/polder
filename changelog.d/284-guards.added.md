- The API gateway checks all text it retrieves with local rules (#284). The log names a snippet that
  seems to give the model orders, with an id to find the document, invisible characters that can
  hold a text are removed, and `guards.pii.redact` can replace BSNs, IBANs, email addresses, and
  phone numbers before the model, the source panel, and the stored chat get them. Redaction is off
  by default and is not anonymization; see `docs/security.md`.
