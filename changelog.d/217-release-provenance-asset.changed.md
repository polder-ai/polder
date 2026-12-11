- Releases now include the signed build provenance (a Sigstore bundle) as the asset
  `polder-<release>.intoto.jsonl`, so OpenSSF Scorecard and
  `gh attestation verify --bundle` (without GitHub's attestation API) can find it (#217).
