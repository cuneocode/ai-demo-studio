"""Git tree modes shared by state reads and toolbox fingerprints."""

from typing import Final

GIT_FILE_MODE: Final[str] = "100644"
GIT_EXECUTABLE_FILE_MODE: Final[str] = "100755"
GIT_SYMLINK_MODE: Final[str] = "120000"
