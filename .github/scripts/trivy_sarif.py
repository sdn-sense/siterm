#!/usr/bin/env python3
"""Turn Trivy JSON reports into SARIF for code scanning and count vulnerabilities no Trivy alert has covered yet."""

import argparse
import glob
import json
import os
import subprocess
import sys
import tempfile

TOOL = "Trivy"
SEVERITIES = ("CRITICAL", "HIGH")


def filterReport(report):
    """Keep only fixable HIGH/CRITICAL vulnerabilities in a Trivy report and return their IDs."""
    ids = set()
    for result in report.get("Results") or []:
        vulns = [v for v in result.get("Vulnerabilities") or [] if v.get("Severity") in SEVERITIES and v.get("FixedVersion")]
        result["Vulnerabilities"] = vulns
        for key in ("Secrets", "Misconfigurations", "Licenses", "Packages"):
            result.pop(key, None)
        ids.update(v["VulnerabilityID"] for v in vulns)
    return ids


def toSarif(jsonPath, category, trivyImage):
    """Convert a Trivy JSON report to SARIF with trivy convert and give it its own code scanning category."""
    workdir, name = os.path.split(jsonPath)
    out = subprocess.run(
        ["docker", "run", "--rm", "-v", f"{workdir}:/r:ro", trivyImage, "convert", "--quiet", "--format", "sarif", f"/r/{name}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    sarif = json.loads(out)
    for run in sarif.get("runs") or []:
        run["automationDetails"] = {"id": category}
    return sarif


def knownRules(repo):
    """Return the rule IDs of every Trivy code scanning alert in the repository, in any state."""
    out = subprocess.run(
        ["gh", "api", "--paginate", f"repos/{repo}/code-scanning/alerts?tool_name={TOOL}&per_page=100", "--jq", ".[].rule.id"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    return set(out.split())


def main():
    """Write one SARIF file per image report and output how many vulnerabilities are new to code scanning."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reportdir", help="directory with Trivy JSON reports")
    parser.add_argument("sarifdir", help="directory to write SARIF files to")
    parser.add_argument("--repo", required=True, help="owner/name of the repository with the code scanning alerts")
    parser.add_argument("--trivy-image", required=True, help="Trivy container image used for trivy convert")
    args = parser.parse_args()

    os.makedirs(args.sarifdir, exist_ok=True)
    found = set()
    with tempfile.TemporaryDirectory() as tmp:
        for path in sorted(glob.glob(os.path.join(args.reportdir, "*.json"))):
            with open(path, encoding="utf-8") as fd:
                report = json.load(fd)
            found |= filterReport(report)
            name = os.path.splitext(os.path.basename(path))[0]
            filtered = os.path.join(tmp, f"{name}.json")
            with open(filtered, "w", encoding="utf-8") as fd:
                json.dump(report, fd)
            with open(os.path.join(args.sarifdir, f"{name}.sarif"), "w", encoding="utf-8") as fd:
                json.dump(toSarif(filtered, f"trivy/{name}/", args.trivy_image), fd)

    new = found - knownRules(args.repo)
    text = f"Fixable HIGH/CRITICAL vulnerabilities: {len(found)}, new to code scanning: {len(new)}"
    if new:
        text += "\n\n" + "\n".join(f"- {vid}" for vid in sorted(new))
    print(text)
    for var, line in (("GITHUB_STEP_SUMMARY", text + "\n"), ("GITHUB_OUTPUT", f"new={len(new)}\n")):
        if os.environ.get(var):
            with open(os.environ[var], "a", encoding="utf-8") as fd:
                fd.write(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
