- After a change of `embeddings.model`, vectors of the previous model are no longer reused or mixed
  with new ones, also when both models have the same dimension. Each shard now records its model. If
  you changed the model before this release, run the agent's rebuild command once with
  `--force-full` (#506).
