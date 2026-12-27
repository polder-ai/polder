- On Windows, the agents no longer lose log lines when a full log file is open in a second process,
  such as an index rebuild next to the running agent. They keep writing to the current file, which
  can grow past its limit meanwhile, and start a new one once the other process has closed it (#525).
