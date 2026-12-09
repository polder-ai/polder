- `polder start` and the bundle (macOS, Windows, Linux) now refuse to start a llama-server whose
  model file does not match its SHA-256 pin in `tools/models.yaml`, like the systemd units and the
  Windows task already did. A stamp beside the model keeps later starts fast (#311).
