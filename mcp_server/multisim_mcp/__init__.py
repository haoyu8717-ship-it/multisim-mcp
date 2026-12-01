"""Unofficial Multisim MCP server."""

import os as _os

__version__ = "1.3.0rc3"

_DEFAULTS = {
    "MULTISIM_MCP_WORKER_PYTHON": r"C:\MultisimMcp\python32\python.exe",
    "MULTISIM_MCP_TEMPLATE_DIR": r"C:\MultisimMcp\component-pack",
    "MULTISIM_MCP_WORKDIR": r"C:\MultisimMcp\work",
    "MULTISIM_MCP_ARTIFACT_EXPORT_DIR": r"C:\MultisimMcp\exports",
    "MULTISIM_MCP_MASTER_DB_DIR": r"C:\MultisimMcp\component-db",
    "MULTISIM_MCP_EWD": r"C:\MultisimMcp\codec\node_modules\electronics-workbench-decoder\dist\ewd.js",
    "MULTISIM_MCP_EWE": r"C:\MultisimMcp\codec\node_modules\electronics-workbench-decoder\dist\ewe.js",
    "MULTISIM_MCP_NGSPICE": r"C:\MultisimMcp\multisim-spice\vendor\Spice64\bin\ngspice_con.exe",
}
for _k, _v in _DEFAULTS.items():
    if _k not in _os.environ and (_k.endswith("_DIR") or _k.endswith("_WORKDIR") or _os.path.exists(_v)):
        _os.environ[_k] = _v

