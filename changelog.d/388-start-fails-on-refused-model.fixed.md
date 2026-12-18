- `polder start` no longer says "Polder is ready" when run-all did not start a service because of
  a configuration problem, such as a model that does not match its pin. It names the service and
  the reason (which says to download the model again) and exits with code 1 (#388).
