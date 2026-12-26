- Stopping a scheduled task of `deploy/windows/install-as-task.ps1` now also stops its llama-server;
  when you update, end the old llama-server once. The script also gives the task account access to
  llama.cpp, and stops before it changes anything when that account cannot read Python, the packages
  or the model. See [Deployment](docs/deployment.md#7-windows).
