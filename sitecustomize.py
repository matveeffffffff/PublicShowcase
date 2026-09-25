from __future__ import annotations

import site
from pathlib import Path

venv_site_packages = Path(__file__).resolve().parent / ".venv" / "Lib" / "site-packages"
if venv_site_packages.is_dir():
    site.addsitedir(str(venv_site_packages))
