"""Compatibility switch for deployments sharing storage with an older Server."""

import os


LEGACY_SESSION_WRITES = os.environ.get("SAGE_V2_LEGACY_SESSION_WRITES") == "1"
