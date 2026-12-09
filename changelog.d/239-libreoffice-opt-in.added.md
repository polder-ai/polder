- An installed LibreOffice can be found, checked, and switched on for `.doc` and `.xls` without
  editing `config.yaml`: `python -m polder_sdk.libreoffice detect`, `enable PATH`, `status`, and
  `disable`, and the setup jobs `find-libreoffice` and `libreoffice`. Polder runs `soffice
  --version` once in a throwaway profile, accepts only an absolute path to an executable named
  `soffice`, checks the program again before every conversion (this also applies to
  `parsers.libreoffice_path`), and falls back to the built-in reader when a conversion fails. It
  never installs or downloads LibreOffice, and uploads never use it. The Administration screen is
  still to come (#239).
