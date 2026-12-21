- CI checks every change that touches the data folder against the previous release: that
  release's code writes a data folder, and the new build must keep its profile, configuration,
  index, and chat threads, reading Word files again and adding the keyword index as it should
  (#471). The install guide's Update section lists what an update keeps and what it builds again.
