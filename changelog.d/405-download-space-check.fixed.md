- The free-space check before a model download now counts every byte the download will write:
  the Hugging Face snapshot files, and a file of the right size with the wrong hash, which is
  downloaded again. A download that does not fit stops before it starts, with the space needed
  and the space free (#405).
