"""Shared fixtures that keep the suite independent of installed provider CLIs."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


def stub_provider_clis():
    """Shadow the real CLIs and the list of open Boards, so tests never use the network, an account or the user's own state."""
    directory = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(directory.cleanup)
    for name in ("claude", "codex", "agy", "curl"):
        path = Path(directory.name) / name
        path.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        path.chmod(0o755)
    environment = patch.dict(os.environ, {"PATH": f"{directory.name}{os.pathsep}{os.environ['PATH']}",
                                          "XDG_STATE_HOME": f"{directory.name}/state"})
    environment.start()
    unittest.addModuleCleanup(environment.stop)
