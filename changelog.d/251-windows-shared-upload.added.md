- Administrators on Windows can now add a file to the shared documents folder from the chat box.
  The agent holds a file handle on every folder from the root to the file, so a junction swapped
  in at the same moment cannot redirect the write or the delete. A documents folder on a network
  share is not offered on Windows (#251).
