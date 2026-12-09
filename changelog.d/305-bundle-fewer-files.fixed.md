- The bundles hold far fewer files, so extracting the Windows ZIP is faster on a computer whose
  security software scans every new file. The build leaves out what nothing reads at run time: C
  and C++ headers of `torch` and `numpy`, the test suites of Python and its packages, `.pyi`
  stubs, and in the gateway the type declarations, source maps, TypeScript sources, Markdown,
  and test and documentation folders. License, notice, authors and readme files always stay. The rules are in
  `tools/bundle.yaml`, and the build imports the pruned packages to check them (#305).
