"""
Setup tools script for SiteRM Site Frontend.
Authors:
  Justas Balcas jbalcas (at) es (dot) net

Date: 2022/05/20
"""

from setuptools import setup

from setupUtilities import VERSION, collect_files, get_py_modules, list_packages

# Cronjobs which are running also have to be prepared with correct timing.
# Also another cronjob, which monitors config file and modifies cronjobs if needed.
# Currently it is allowed to specify only minutes and up to 30 minutes.
# This is how CRONJOBS are handled and division is done only for the current hour.
SCRIPTS = [
    "packaging/general/Config-Fetcher",
    "packaging/general/siterm-debugger",
    "packaging/general/siterm-bgprocess",
    "packaging/general/siterm-liveness",
    "packaging/general/siterm-readiness",
    "packaging/general/siterm-log-archiver",
    "packaging/siterm-site-fe/scripts/siterm-fe-helper",
    "packaging/siterm-site-fe/scripts/siterm-traffic-map",
    "packaging/siterm-site-fe/scripts/siterm-ansible-runner",
    "packaging/siterm-site-fe/scripts/siterm-usertool",
    "packaging/siterm-site-fe/scripts/SwitchWorker",
    "packaging/siterm-site-fe/scripts/DBCleaner-service",
    "packaging/siterm-site-fe/scripts/siterm-sense-login",
]
for sectionName in [
    "LookUpService",
    "SNMPMonitoring",
    "BGPMonitoring",
    "DBWorker",
    "PolicyService",
    "Validator",
    "SenseOMonitor",
    "SlackReporter",
]:
    SCRIPTS.append(f"packaging/siterm-site-fe/scripts/{sectionName}-update")

setup(
    name="SiteRMSiteFE",
    version=f"{VERSION}",
    long_description="End Site-RM Site installation",
    author="Justas Balcas",
    author_email="juztas@gmail.com",
    url="https://sdn-sense.dev",
    download_url=f"https://github.com/sdn-sense/siterm/archive/refs/tags/{VERSION}.tar.gz",
    keywords=["End Site-RM", "system", "monitor", "SDN", "end-to-end"],
    package_dir={"": "src/python/"},
    packages=["SiteFE", "SiteRMLibs"] + list_packages(["src/python/SiteFE/", "src/python/SiteRMLibs/"]),
    install_requires=[],
    py_modules=get_py_modules(["src/python/SiteFE/", "src/python/SiteRMLibs"]),
    scripts=SCRIPTS,
    include_package_data=True,
    data_files=collect_files("release/", "/SiteFE/release"),
)
