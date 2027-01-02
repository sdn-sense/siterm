#!/usr/bin/env python3
"""Clean all database"""

import sys

from SiteRMLibs.MainUtilities import getDBConn, getVal


def cleanDB(sitename):
    """Clean All DB"""
    dbI = getVal(getDBConn("Delete"), sitename=sitename)
    dbI._clean("ALL", "ALL")  # pylint: disable=protected-access  # skipcq: PYL-W0212
    dbI._cleantable("servicestates", "")  # pylint: disable=protected-access  # skipcq: PYL-W0212


if __name__ == "__main__":
    cleanDB(sys.argv[1])
