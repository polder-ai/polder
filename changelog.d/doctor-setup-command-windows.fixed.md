- On Windows, `polder doctor` in a source checkout now suggests `py -3 tools/setup.py --profile
  auto` (and `--profile <id>` for a profile that does not fit), as the README does, instead of
  `python3 tools/setup.py ...`, which often fails there. The same goes for the setup commands in
  `run-all` (a missing profile record, `--bootstrap`, a missing pnpm, missing prerequisites) and
  in `python -m polder_sdk.profile select` and the hardware-change warning.
