"""Home Cloud hub (internal name: Server Hub). Python 3.12 standard library only.

See docs/INTERFACES.md for the contract other modules build against (v2: docs/INTERFACES-v2-*.md).
"""
import os
from pathlib import Path

__version__ = "2.0.0"

NAME = "Home Cloud"

# The one live location. An instance whose --home is anything else is a TEST instance (see hub.config).
LIVE_HOME = Path(os.environ.get("USERPROFILE") or Path.home()) / "ServerHub"

# Addendum H7: modules started by "serve", in this order. A missing module is logged and skipped.
# v2 (homecloud-v2.md, integrated 2026-12-10): simpleui (the owner's simple tabbed app, /app/ and /api/simple/...),
# clouddrive (H12.8, the cloud drive API), assistant (H16, Claude in the app), upgrades (H17, the daily upgrade check;
# it also finishes or announces a self-update, hub\selfupdate.py, when it starts). The U14 appdist and U15 uievents
# modules are NOT part of this build (the owner's simple app replaced U15's UI; the live desktop app needs no appdist).
# 2026-12-15: usage (Claude's plan usage, read by the hub itself; before assistant and upgrades, which feed it).
V1_MODULES = ("hub.agents", "hub.chat", "hub.doctor", "hub.compress", "hub.deploy", "hub.backport",
              "hub.massdelete", "hub.views", "hub.files", "hub.pairing")
V2_MODULES = ("hub.simpleui", "hub.clouddrive", "hub.usage", "hub.assistant", "hub.upgrades")
MODULE_ORDER = V1_MODULES + V2_MODULES

# Core services started before the modules (spec 9/U4 "serve").
CORE_SERVICES = ("keeper", "events", "tsserve", "apphealth", "fence")
