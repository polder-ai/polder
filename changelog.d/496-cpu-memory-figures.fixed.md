- The memory check and the notes of `cpu-32gb` and `cpu-48gb` now count the memory llama.cpp's
  processor build takes for repacked weights: about 18 and 43 GB in all, not 15 and 30. Automatic
  profile choice does not change; `polder doctor` now warns when one of them was chosen by hand on a
  computer with less memory than that (#496).
