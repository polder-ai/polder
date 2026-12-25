- The API gateway now refuses to start when `fusion.language` (or `POLDER_FUSION_LANGUAGE`) names
  another language than the top-level `language`. Before, fusion and the gateway could answer in
  different languages, for example a Dutch fixed text inside an English answer. Remove
  `fusion.language`, or set both to the same value (#461).
