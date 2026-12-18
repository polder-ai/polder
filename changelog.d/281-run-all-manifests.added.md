- `tools/run-all.py` reads the agent manifests: an agent that is not built in starts without a
  `tools/run-all.yaml` entry once `polder.yaml` sets `agents.<id>.enabled: true`, and an agent
  whose folder or manifest the gateway would skip is not started, with the reason in the log,
  `polder status`, and `polder doctor` (#281). Such an agent passes every rule of the gateway's
  manifest check, runs only through the one console script installed for it in the Python that
  runs it, gets a reduced environment without the llama-server key, and stays off when
  `polder.yaml` cannot be read. run-all sets `POLDER_ROOT` to its installation when it is unset
  and refuses to start when it names another one.
