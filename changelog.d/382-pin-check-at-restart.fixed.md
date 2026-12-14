- run-all checks a model against its pin again when it restarts llama-server after a crash, not
  only at the first start. A model that changed meanwhile is refused and the restart waits for the
  usual backoff (#382).
