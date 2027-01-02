#!/usr/bin/env python3
# pylint: disable=E1101, C0301
"""
Ansible Backend
Calls Ansible Runner to get Switch configs, Apply configs,
Calls Parser if available to parse additional Info from switch Out

Authors:
  Justas Balcas jbalcas (at) es (dot) net

Date: 2021/12/01
"""

import glob
import json
import os
import random
import time
import traceback

import ansible_runner
import yaml
from SiteRMLibs.Backends import parsers
from SiteRMLibs.CustomExceptions import ConfigException, PluginException
from SiteRMLibs.MainUtilities import getLoggingObject, getTempDir, withTimeout


class Switch:
    """Ansible Switch Module"""

    def __init__(self, config, sitename):
        self.parsers = parsers.ALL
        self.defVlans = parsers.MAPPING
        self.config = config
        self.sitename = sitename
        self.logger = getLoggingObject(config=self.config, service="SwitchBackends")
        self.ansibleErrs = {}
        self.verbosity = 0

    @staticmethod
    def activate(_inputDict, _actionState):
        """Activating state actions."""
        return True

    def getAnsErrors(self, ansOut):
        """Get Ansible errors"""
        failures = False
        if not ansOut or not ansOut.stats:
            return failures
        for fkey in ["dark", "failures"]:
            for host in ansOut.stats.get(fkey, {}):
                for hostEvents in ansOut.host_events(host):
                    err = hostEvents.get("event_data", {}).get("res", {})
                    if hostEvents.get("event") in ["runner_on_ok", "runner_on_start"]:
                        continue
                    if not err:
                        continue
                    self.ansibleErrs.setdefault(host, {}).setdefault(fkey, [])
                    self.ansibleErrs[host][fkey].append(err)
                    self.logger.info("Ansible Error for %s: %s", host, err)
                    failures = True
        return failures

    def writeInventoryInfo(self, out, subitem=""):
        """Write Ansible Inventory file (used only in a single apply)"""
        fname = f"{self.config.get('ansible', 'inventory' + subitem)}"
        with open(fname, "w", encoding="utf-8") as fd:
            fd.write(yaml.dump(out))

    def getInventoryInfo(self, hosts=None, subitem=""):
        """Get Inventory Info. If hosts specified, only return for specific hosts"""
        with open(self.config.get("ansible", "inventory" + subitem), "r", encoding="utf-8") as fd:
            out = yaml.safe_load(fd.read())
        if hosts:
            tmpOut = {}
            for osName, oshosts in out.items():
                for hostname, hostdict in oshosts.get("hosts", {}).items():
                    if hostname in hosts:
                        tmpOut.setdefault(osName, {"hosts": {}})
                        tmpOut[osName]["hosts"].setdefault(hostname, hostdict)
            return tmpOut
        return out

    def _getRotateArtifacts(self, playbook, subitem=""):
        """Get Rotate Artifacts Counter"""
        # This is a hack to make sure we have unique artifacts count.
        # And also that cleanup process is dony only by getfacts playbook.
        if playbook == "getfacts.yaml":
            return self.config.get("ansible", "rotate_artifacts" + subitem) + random.randint(1, 100)
        # If we are not running getfacts playbook, we should not rotate artifacts.
        # Just in case - increase it 200 times.
        return self.config.get("ansible", "rotate_artifacts" + subitem) + 500

    def __getVerbosity(self, subitem):
        """Get Verbosity level for Ansible Runner"""
        if self.verbosity != 0:
            return self.verbosity
        verbosity = self.config.getint("ansible", "verbosity" + subitem)
        return min(verbosity, 7)

    def __logAnsibleOutput(self, ansOut):
        """Log Ansible Output"""
        # Log ansible output directory
        if ansOut and hasattr(ansOut, "config") and ansOut.config and hasattr(ansOut.config, "artifact_dir"):
            self.logger.info("Ansible output dir for fruntime: %s", ansOut.config.artifact_dir)
        if ansOut and hasattr(ansOut, "stdout") and ansOut.stdout:
            for line in ansOut.stdout:
                self.logger.debug("[STDOUT] %s", line)
        else:
            self.logger.debug("No stdout available from ansible_runner.")
        if ansOut and hasattr(ansOut, "stderr") and ansOut.stderr:
            for line in ansOut.stderr:
                self.logger.debug("[STDERR] %s", line)
        else:
            self.logger.debug("No stderr available from ansible_runner.")
        if ansOut and hasattr(ansOut, "stats") and ansOut.stats:
            for key, value in ansOut.stats.items():
                self.logger.debug("[STATS] %s: %s", key, value)

    @withTimeout(120)
    def _executeAnsible(self, playbook, hosts=None, subitem=""):
        """Execute Ansible playbook"""
        # As we might be running multiple workers, we need to make sure
        # cleanup process is done correctly.
        retryCount = self.config.getint("ansible", "ansible_runtime_retry")
        limit = ",".join(hosts) if isinstance(hosts, (list, tuple, set)) else hosts
        while retryCount > 0:
            try:
                ansOut = ansible_runner.run(
                    private_data_dir=self.config.get("ansible", "private_data_dir" + subitem),
                    inventory=self.config.get("ansible", "inventory" + subitem),
                    playbook=playbook,
                    limit=limit or None,
                    rotate_artifacts=self._getRotateArtifacts(playbook, subitem),
                    debug=self.config.getboolean("ansible", "debug" + subitem),
                    verbosity=self.__getVerbosity(subitem),
                    ignore_logging=self.config.getboolean("ansible", "ignore_logging" + subitem),
                    envvars={
                        "ANSIBLE_RUNNER_IDLE_TIMEOUT": str(self.config.getint("ansible", "ansible_runtime_idle_timeout")),
                        "ANSIBLE_RUNNER_TIMEOUT": str(self.config.getint("ansible", "ansible_runtime_job_timeout")),
                    },
                )
                self.__logAnsibleOutput(ansOut)
                return ansOut
            except FileNotFoundError as ex:
                self.logger.error("Ansible playbook got FileNotFound (usually cleanup. Will retry in 5sec): %s", ex)
                self.logger.debug("Exception happened for %s on hosts %s with subitem %s", playbook, hosts, subitem)
                retryCount -= 1
                time.sleep(self.config.getint("ansible", "ansible_runtime_retry_delay"))
            except Exception as ex:
                self.logger.error("Ansible playbook got unexpected Exception: %s", ex)
                self.logger.debug(
                    "Exception happened for %s on hosts %s with subitem %s",
                    playbook,
                    hosts,
                    subitem,
                    exc_info=True,
                )
                self.logger.debug("Full traceback: %s", traceback.format_exc())
                retryCount -= 1
                time.sleep(self.config.getint("ansible", "ansible_runtime_retry_delay"))
        raise PluginException("Ansible playbook execution failed after 3 retries. Check logs for more details.")

    def getAnsNetworkOS(self, host, subitem=""):
        """Get Ansible network os from hosts file"""
        return self.getHostConfig(host, subitem).get("ansible_network_os", "")

    def getHostConfig(self, host, subitem=""):
        """Get Ansible Host Config"""
        fname = f"{self.config.get('ansible', 'inventory_host_vars_dir' + subitem)}/{host}.yaml"
        if not os.path.isfile(fname):
            raise ConfigException(f"Ansible config file for {host} not available.")
        with open(fname, "r", encoding="utf-8") as fd:
            out = yaml.safe_load(fd.read())
        return out

    def writeHostConfig(self, host, out, subitem=""):
        """Write Ansible Host config file"""
        fname = f"{self.config.get('ansible', 'inventory_host_vars_dir' + subitem)}/{host}.yaml"
        if not subitem and not os.path.isfile(fname):
            raise ConfigException(f"Ansible config file for {host} not available.")
        with open(fname, "w", encoding="utf-8") as fd:
            fd.write(yaml.dump(out))

    def applyNewConfig(self, hosts=None, subitem="", templateName="applyconfig.yaml"):
        """Apply new config and run ansible playbook"""
        self.verbosity = 0
        retries = 3
        self.ansibleErrs = {}
        while retries > 0:
            try:
                ansOut = self._executeAnsible(templateName, hosts, subitem)
            except ValueError as ex:
                raise ConfigException(f"Got Value Error. Ansible configuration exception {ex}") from ex
            failures = self.getAnsErrors(ansOut)
            if failures:
                self.logger.error("Ansible applyconfig failed. Retrying (out of %s) after 5sec sleep", retries)
                retries -= 1
                time.sleep(5)
                self.verbosity = 7
                continue
            retries = 0
        return ansOut, self.ansibleErrs

    @staticmethod
    def _cleanupStaleFactsFiles(logger=None, maxage=3600):
        """Remove leaked ``ansible_facts_*.json`` temp files."""
        now = time.time()
        for fname in glob.glob(os.path.join(getTempDir(), "ansible_facts_*.json")):
            try:
                if now - os.path.getmtime(fname) > maxage:
                    os.unlink(fname)
            except OSError as ex:
                if logger:
                    logger.warning(f"Could not remove stale ansible facts file {fname}: {ex}")

    def _readFactsFile(self, fname):
        """Load an ``ansible_facts_file`` temp file and delete it afterwards."""
        facts = {}
        if not os.path.isfile(fname):
            self.logger.error("Ansible facts file %s not available. There might be issues.", fname)
            return facts
        try:
            with open(fname, "r", encoding="utf-8") as fd:
                facts = json.load(fd)
        except (OSError, ValueError) as ex:
            self.logger.error("Could not parse JSON from %s: %s", fname, ex)
        try:
            os.unlink(fname)
        except OSError as ex:
            self.logger.warning("Could not remove ansible facts file %s: %s", fname, ex)
        return facts

    def getFacts(self, hosts=None, subitem=""):
        """Get All Facts for all Ansible Hosts"""
        self.ansibleErrs = {}
        self._cleanupStaleFactsFiles(self.logger)
        try:
            ansOut = self._executeAnsible("getfacts.yaml", hosts, subitem)
        except ValueError as ex:
            raise ConfigException(f"Got Value Error. Ansible configuration exception {ex}") from ex
        out = {}
        if not ansOut or not ansOut.stats:
            # ansible-runner leaves stats unset when the playbook fails before any host runs (e.g. an unknown module)
            msg = f"getfacts.yaml produced no Ansible stats (status {getattr(ansOut, 'status', None)}, rc {getattr(ansOut, 'rc', None)}). See the Ansible output in this log."
            self.logger.error(msg)
            targets = [hosts] if isinstance(hosts, str) else list(hosts or [])
            if not targets:
                raise PluginException(msg)
            for host in targets:
                self.ansibleErrs.setdefault(host, {}).setdefault("failures", []).append({"msg": msg})
            return out, self.ansibleErrs
        for host in ansOut.stats["ok"]:
            out.setdefault(host, {})
            for host_events in ansOut.host_events(host):
                if host_events["event"] != "runner_on_ok":
                    continue
                action = host_events["event_data"]["task_action"]
                if action not in self.parsers:
                    self.logger.warning("Unsupported NOS. There might be issues. Contact dev team")
                out[host] = host_events
                host_events.setdefault("event_data", {}).setdefault("res", {}).setdefault("ansible_facts", {})
                # Output too big to inline is handed back as a temp file path instead.
                if "ansible_facts_file" in host_events["event_data"]["res"]:
                    res = host_events["event_data"]["res"]
                    res["ansible_facts"] = self._readFactsFile(res["ansible_facts_file"]["file"])
                # If it still remains empty, we report error
                if not host_events["event_data"]["res"]["ansible_facts"]:
                    msg = f"No facts available for {host}. There might be issues."
                    self.logger.error("%s. Run ansible-runner manually and inform dev team.", msg)
                    self.ansibleErrs.setdefault(host, {}).setdefault("failures", [])
                    self.ansibleErrs[host]["failures"].append({"msg": msg})
        self.getAnsErrors(ansOut)
        return out, self.ansibleErrs

    @staticmethod
    def getports(inData):
        """Get ports from ansible output"""
        return inData.get("event_data", {}).get("res", {}).get("ansible_facts", {}).get("ansible_net_interfaces", {}).keys()

    def getvlanports(self, inData):
        """Get vlan ports from ansible output"""
        vlanports = []
        for portname, portdata in inData.get("event_data", {}).get("res", {}).get("ansible_facts", {}).get("ansible_net_interfaces", {}).items():
            if portname.lower().startswith("vlan"):
                vlanports.append(portname)
            elif portdata.get("tagged"):
                self.logger.debug("[NewFeature] Port %s is tagged, adding to vlanports", portname)
                vlanports.append(portname)
        return vlanports

    @staticmethod
    def getPortMembers(inData, port):
        """Get port members from ansible output"""
        return inData.get("event_data", {}).get("res", {}).get("ansible_facts", {}).get("ansible_net_interfaces", {}).get(port, {}).get("channel-member", [])

    @staticmethod
    def getportdata(inData, port):
        """Get port data from ansible output"""
        return inData.get("event_data", {}).get("res", {}).get("ansible_facts", {}).get("ansible_net_interfaces", {}).get(port, {})

    def getvlans(self, inData):
        """Get vlans from ansible output"""
        swname = inData.get("event_data", {}).get("host", "")
        tmpout = self.getvlanports(inData)
        if self.config.has_option(swname, "allvlans") and self.config.get(swname, "allvlans"):
            return tmpout
        # If we reach here, means allvlans flag is false. It should include into model only SENSE Vlans.
        out = []
        if self.config.has_option(swname, "all_vlan_range_list") and self.config.get(swname, "all_vlan_range_list"):
            for item in tmpout:
                vlanid = self.getVlanKey(item)
                if isinstance(vlanid, int):
                    if vlanid in self.config.get(swname, "all_vlan_range_list"):
                        out.append(item)
                else:
                    self.logger.warning("Issue with vlan name %s. Not able to make integer", item)
                    out.append(item)
        else:
            # This point to an issue in SiteRM configuration. In this case we return all vlans
            self.logger.warning("There is an issue with all vlans range configuration. Contact DEV Team")
            return tmpout
        return out

    @staticmethod
    def getVlanKey(port):  # pylint: disable=too-many-return-statements
        """Normalize Vlan Key between diff switches"""
        if port.startswith("Vlan_"):
            return int(port[5:])
        if port.startswith("Vlan "):
            return int(port[5:])
        if port.startswith("Vlan"):
            return int(port[4:])
        # Junos MX/PTX virtual-switch naming: VLAN-<id>
        if port.startswith("VLAN-"):
            suffix = port[5:]
            if suffix.isdigit():
                return int(suffix)
        if port[-4:].isdigit():
            return int(port[-4:])
        if port.split(".")[-1].isdigit():
            return int(port.split(".")[-1])
        return port

    def getvlandata(self, inData, vlan):
        """Get vlan data from ansible output"""
        return self.getportdata(inData, vlan)

    @staticmethod
    def getfactvalues(inData, key):
        """Get custom command output from ansible output, like routing, lldp, mac"""
        return inData.get("event_data", {}).get("res", {}).get("ansible_facts", {}).get(key, {})

    def nametomac(self, inData, key):
        """Return all mac's associated to that host. Not in use for RAW plugin"""
        macs = inData.get("event_data", {}).get("res", {}).get("ansible_facts", {}).get("ansible_net_info", {}).get("macs", [])
        if macs and isinstance(macs, str):
            return [macs]
        if macs and isinstance(macs, list):
            return macs
        self.logger.debug("Warning. Mac info not available for switch %s. Path links might be broken.", key)
        return []
