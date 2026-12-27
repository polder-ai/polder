- A chat keeps the options a question was asked with: a calculation, its project, and picked
  sources. The thread API returns them as `ask`, so a retry after a reload can ask the same thing
  (#458).
- A chat question that fails right after it was stored, before the search starts, now leaves its
  failure in the chat like every other failed answer (#458).
- **Try again** under a failed answer repeats the question with the options it was asked with (a
  calculation, its project, or picked sources), also after a reload. Before, a reloaded calculation
  was asked again as an ordinary question (#458).
