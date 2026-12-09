- `polder start` and the bundle (macOS, Windows, Linux) now refuse to start a llama-server whose
  model file does not match its SHA-256 pin in `tools/models.yaml`, or whose entry has no pin, or
  when the inventory cannot be read. Unlike the systemd units and the Windows task, which hash at
  every start, run-all keeps a stamp beside the model so later starts stay fast (#311).
