"""Shared fixtures that keep the suite independent of installed provider CLIs."""

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


def stub_provider_clis():
    """Shadow the real CLIs so tests never use the network, an account or a login."""
    directory = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(directory.cleanup)
    for name in ("claude", "codex", "agy", "curl"):
        path = Path(directory.name) / name
        path.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        path.chmod(0o755)
    environment = patch.dict(os.environ, {"PATH": f"{directory.name}{os.pathsep}{os.environ['PATH']}"})
    environment.start()
    unittest.addModuleCleanup(environment.stop)
