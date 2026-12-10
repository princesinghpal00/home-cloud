"""Home Cloud hub (internal name: Server Hub). Python 3.12 standard library only.

See docs/INTERFACES.md for the contract other modules build against.
"""
import os
from pathlib import Path

__version__ = "1.0.0"

NAME = "Home Cloud"

# The one live location. An instance whose --home is anything else is a TEST instance (see hub.config).
LIVE_HOME = Path(os.environ.get("USERPROFILE") or Path.home()) / "ServerHub"

# Addendum H7: modules started by "serve", in this order. A missing module is logged and skipped.
MODULE_ORDER = ("hub.agents", "hub.chat", "hub.doctor", "hub.compress", "hub.deploy", "hub.backport",
                "hub.massdelete", "hub.views", "hub.files", "hub.pairing", "hub.simpleui", "hub.assistant")

# Core services started before the modules (spec 9/U4 "serve").
CORE_SERVICES = ("keeper", "events", "tsserve", "apphealth", "fence")
