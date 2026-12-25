- A profile can set the number of slots of the inference server with `llama.parallel`. run-all
  logs the slots and the context of one slot at every start, shows them in `--list`, and warns
  when one slot cannot hold fusion's prompt budget plus the answer (#464).
