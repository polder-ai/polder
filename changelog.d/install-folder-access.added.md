- `polder doctor` warns when other local accounts may change what Polder runs from its install
  folder: the folder itself, `agents/`, `tools/`, each agent folder and its `agent.yaml`, or the
  folders above it (Windows: the access list grants write rights, or the right to rename what is
  in a folder above, to anyone but you, SYSTEM, Administrators and TrustedInstaller; macOS and
  Linux: group- or world-writable, owned by another user, a folder above without the sticky bit,
  or an access list), because Polder trusts the agent manifests there like code. A path it cannot
  read is reported as not checked. The Windows install guides now extract to a folder of your own,
  `%LOCALAPPDATA%\Programs\Polder\polder-<release>`, instead of a folder on the system drive.
