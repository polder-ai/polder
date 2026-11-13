# Community profiles

System profiles contributed by the community for hardware classes the maintainers don't run
themselves. Each one was measured on the contributor's machine, often a single one, and is **not
verified by the maintainers**: treat its settings as a starting point and its numbers as one
observation. They follow the same schema and rules as the profiles one level up; see
[../README.md](../README.md) for both and for the contribution checklist.

| Profile | Role | Hardware class | Source |
|---|---|---|---|
| [`strix-halo-serving`](strix-halo-serving.yaml) | serving | AMD Ryzen AI Max (Strix Halo), 128 GB unified memory, Vulkan | issue #6, measured on one machine (Windows 11) |

- One file per hardware class: `<id>.yaml`, with `profile.id` equal to the file name.
- Settings only: no hostnames, user names, personal paths, or machine names.
- Measurements go in the top-level `measured:` block, with the date and tool versions.
- The profile tests validate every file here against the agents' `config.example.yaml`.

Use one by pointing Polder at this directory:

```bash
POLDER_PROFILES_DIR=profiles/community POLDER_PROFILE=<id> uv run polder-filesystem-pipeline
POLDER_PROFILES_DIR=profiles/community python3 tools/run-all.py --profile <id>
```

A relative `POLDER_PROFILES_DIR` resolves against the working directory. When you set it
permanently (see [Setting the profile permanently](../README.md#setting-the-profile-permanently)),
use the absolute path of `profiles/community`. While it is set, only the profiles in this
directory are available.
