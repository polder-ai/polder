- The setup wizard's indexing and finished steps, and a new **Administration > Indexing** page,
  show how far indexing is: the step, files done of the total, failed files, and whether the run
  finished, failed (with the reason), or was interrupted. Next to it they list the folders global
  search covers (#225). The gateway serves this to administrators only, as
  `GET /api/index/status`, from a new `index` block in the filesystem agent's `GET /status`. The
  agent records progress in its database, also for runs in a separate pipeline process; new
  setting `pipeline.progress_interval_s`. See
  [Setup wizard](docs/operations/setup-wizard.md#watching-indexing).
