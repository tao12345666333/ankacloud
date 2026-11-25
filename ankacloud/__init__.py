"""ankacloud: control plane that runs ankaloop agents inside cloud sandboxes."""

from importlib.metadata import PackageNotFoundError, version as _package_version

try:
    __version__ = _package_version("ankacloud")
except PackageNotFoundError:  # running without the package installed
    __version__ = "0.0.0"