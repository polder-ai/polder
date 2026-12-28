- Reading text in images is better shielded: Tesseract no longer inherits the API tokens in the
  environment of an agent, the pictures it reads are no longer in temporary files that other users
  of the computer can open, and it is never started from the working directory.
