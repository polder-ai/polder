- The setup wizard's last step offers an optional "Test this computer": a short run of the chosen
  profile's language model, already on this computer, with a synthetic prompt. It shows the time
  to the first answer words and the generation speed, and recommends keeping the profile or taking
  one with a smaller or larger language model that runs here; the result is recorded in
  `state.json`. The test downloads nothing, can be cancelled, is never needed to finish setup, and
  never changes the profile by itself (#313, #377).
