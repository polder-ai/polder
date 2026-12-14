- run-all checks a model against its pin again when it restarts llama-server after a crash, not
  only at the first start. A model that changed meanwhile is refused and the service stays down:
  there is no backoff and no new hash of the model at every retry. `/status` shows the refusal as
  the last error. A model that cannot be read at that moment still goes through the usual backoff
  (#382).
