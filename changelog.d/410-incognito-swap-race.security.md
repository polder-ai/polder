- On Linux and macOS, the filesystem agent now deletes incognito session files through a handle on
  the ephemeral directory it checked, so swapping that directory for a link at the wrong moment can
  no longer make a delete reach the link's target. Windows keeps the narrower checks (#410).
