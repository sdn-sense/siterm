# pylint: disable=missing-function-docstring,missing-module-docstring,too-many-instance-attributes,arguments-differ,protected-access
import os
import sys

# Make SiteRMLibs, SiteFE and SiteRMAgent importable when running `python -m pytest tests` from src/python.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
