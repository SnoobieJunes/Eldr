# SPDX-License-Identifier: AGPL-3.0-only
"""Run the /eldr handler from a shell: python3 eldrcmd.py status

Debugging helper for the Hermes VM. It calls the same EldrSeat.handle() that the /eldr slash
command calls, so it acts as the owner's human seat. Set ELDR_SEAT_PLUGIN_DIR if the plugin
is not in ~/.hermes/plugins/eldr.
"""
import os
import sys

PLUGIN_DIR = os.environ.get("ELDR_SEAT_PLUGIN_DIR") or os.path.expanduser("~/.hermes/plugins/eldr")
sys.path.insert(0, PLUGIN_DIR)
from eldr_seat import EldrSeat, Settings  # noqa: E402

print(EldrSeat(Settings.from_env()).handle(" ".join(sys.argv[1:])))
