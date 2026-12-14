- Replacing a project document no longer removes the new version when the filesystem agent
  deleted one old version but failed to delete another, or when it is unknown whether an old
  version was deleted, and a limit was then exceeded. The new version stays, so a failed replace
  never leaves the project with less than it had (#384).
