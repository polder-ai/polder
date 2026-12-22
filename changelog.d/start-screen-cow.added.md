- The start screen of a new chat greets you by the time of day in your own time zone, with your
  first name when the identity provider sends one (`given_name`).
- A Holstein cow, the one from the logo, stands on the question field of a new chat. You can click
  her, pick her up, and drop her; she leaves when you send your first question. Hide her in your
  own browser on the start screen, or for everyone with `branding.mascot: false`.
- Agents can say what their index is about: `GET /v1/topics`, capability `topics`. The taxonomy of
  the filesystem agent takes an optional `names` per language for it. The Confluence and Jira agents
  list only the spaces and projects you name in `topics.spaces` and `topics.projects`, because
  everyone who may search the source sees those names.
