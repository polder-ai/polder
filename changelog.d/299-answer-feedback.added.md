- Users can rate an answer as helpful or not, once an administrator turns it on under Administration
  > Answer feedback (`feedback.enabled`, off by default). A rating is private. The user can share it
  for one answer at a time, after seeing exactly what the administrators get: the question and the
  titles of the cited documents, never the user's name or the answer. Answers from projects,
  incognito chats, and chats with files are never shared, and neither are later answers in a chat
  with a private one. A user can take a rating back at any time, also after ratings are turned off:
  a shared answer then keeps a **Take back** button. An administrator can export shared ratings as a question set for
  `tools/eval_citations.py`. See [Ratings of answers](docs/security.md#ratings-of-answers) (#299).
