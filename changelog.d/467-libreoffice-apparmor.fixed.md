- The docs now say how to use LibreOffice on Ubuntu 23.10 and later. There, AppArmor stops `bwrap`
  from setting up the network block, so Polder doesn't use LibreOffice until an administrator
  allows `bwrap` with its own AppArmor profile. Before, only the raw `bwrap` error was shown
  (#467).
