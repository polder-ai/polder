- The `CFBundleVersion` of `Polder.app` now tells betas and release candidates of one release
  apart and rises with every one (`0.1.0b4` gives `0.1.204`, `0.1.0rc1` gives `0.1.301`, `0.1.0`
  gives `0.1.900`), so Spotlight and Launch Services can order them. The version shown to users
  stays `0.1.0` (#394).
