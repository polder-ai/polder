- The gateway now refuses a product name that contains `{{` or `}}`, in Settings and the setup
  wizard (with a message that says why) and in `polder.yaml` (the gateway stops at start). A name
  saved earlier is ignored with a warning and the default applies, as the web app already did
  (#268).
