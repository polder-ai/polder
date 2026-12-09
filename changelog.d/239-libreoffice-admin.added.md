- Administration > Settings has an "Older Office files" section (single-user installations) that
  finds an installed LibreOffice, shows its version, and switches it on or off for `.doc` and `.xls`
  files, with a typed path as fallback that the gateway and the setup job both check. It says
  whether the documents agent restarted. Polder still never ships or downloads LibreOffice, and
  files stored earlier are not read again when you switch. The gateway gains
  `POST /api/setup/libreoffice/find` and `POST /api/setup/libreoffice` (#239).
