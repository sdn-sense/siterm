#!/usr/bin/env python3
"""
    QoS Pause. Keeps the debug request active while QoS is paused;
    Ruler skips QoS for this host while the request is active.
    The process exits at runtime (now + time), which finishes the request.

Title                   : siterm
Date                    : 2026/11/30
"""

from SiteRMLibs.BaseDebugAction import BaseDebugAction


class QosPause(BaseDebugAction):
    """QoS Pause class. Report pause state until runtime."""

    def __init__(self, config, sitename, backgConfig):
        self.config = config
        self.sitename = sitename
        self.backgConfig = backgConfig
        self.requestdict = backgConfig.get("requestdict", {})
        self.service = "QosPause"
        super().__init__()

    def main(self):
        """Report that QoS is paused until runtime"""
        self.logMessage(
            f"QoS paused on {self.requestdict.get('hostname')} until {self.requestdict.get('runtime')} (UTC epoch) "
            f"by {self.requestdict.get('requestedby', 'unknown')}. Reason: {self.requestdict.get('reason', 'not provided')}. "
            "Cancel the request to resume earlier."
        )
        self.jsonout["output"] = [f"QoS paused until {self.requestdict.get('runtime')}"]
        self.jsonout["exitCode"] = 0
