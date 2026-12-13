#!/usr/bin/env python3
"""Open one GitHub issue listing new fixable HIGH/CRITICAL vulnerabilities from Trivy JSON reports."""

import argparse
import glob
import json
import os
import subprocess
import sys

LABEL = "trivy"
KEYS_START = "<!-- trivy-keys:"
KEYS_END = "-->"
SEVERITIES = ("CRITICAL", "HIGH")
MAX_ROWS = 150
# GitHub rejects issue bodies over 65536 characters.
BODY_LIMIT = 60000


def gh(*args, stdin=None):
    """Run a gh CLI command and return its stdout."""
    return subprocess.run(["gh", *args], check=True, capture_output=True, text=True, input=stdin).stdout


def shortImage(name):
    """Drop the registry and namespace from an image reference."""
    return name.rsplit("/", 1)[-1]


def loadFindings(reportDir):
    """Collect fixable HIGH/CRITICAL vulnerabilities, keyed by 'vulnerability|package'."""
    findings = {}
    for path in sorted(glob.glob(os.path.join(reportDir, "*.json"))):
        with open(path, encoding="utf-8") as fd:
            report = json.load(fd)
        image = shortImage(report.get("ArtifactName") or os.path.basename(path))
        for result in report.get("Results") or []:
            for vuln in result.get("Vulnerabilities") or []:
                if vuln.get("Severity") not in SEVERITIES or not vuln.get("FixedVersion"):
                    continue
                key = f"{vuln['VulnerabilityID']}|{vuln['PkgName']}"
                item = findings.setdefault(
                    key,
                    {
                        "id": vuln["VulnerabilityID"],
                        "pkg": vuln["PkgName"],
                        "severity": vuln["Severity"],
                        "fixed": vuln["FixedVersion"],
                        "url": vuln.get("PrimaryURL", ""),
                        "installed": set(),
                        "images": set(),
                    },
                )
                item["installed"].add(vuln.get("InstalledVersion", ""))
                item["images"].add(image)
    return findings


def knownKeys(repo):
    """Return every key already listed in a trivy-labelled issue, open or closed."""
    out = gh("issue", "list", "--repo", repo, "--label", LABEL, "--state", "all", "--limit", "1000", "--json", "body")
    keys = set()
    for issue in json.loads(out):
        body = issue.get("body") or ""
        start = body.find(KEYS_START)
        if start == -1:
            continue
        end = body.find(KEYS_END, start)
        block = body[start + len(KEYS_START) : end if end != -1 else None]
        keys.update(line.strip() for line in block.splitlines() if line.strip())
    return keys


def buildBody(newItems, keys, tag, runUrl, maxRows=MAX_ROWS):
    """Render the issue body: a findings table plus the hidden key list used for de-duplication."""
    rows = sorted(newItems, key=lambda i: (SEVERITIES.index(i["severity"]), i["pkg"], i["id"]))
    lines = [
        (f"The scheduled Trivy scan of the `{tag}` SiteRM images found {len(rows)} new HIGH/CRITICAL vulnerabilities that have a fixed version available."),
        "",
    ]
    if runUrl:
        lines += [f"Scan run and full reports: {runUrl}", ""]
    lines += ["| Severity | Vulnerability | Package | Installed | Fixed in | Images |", "|---|---|---|---|---|---|"]
    for item in rows[:maxRows]:
        vid = f"[{item['id']}]({item['url']})" if item["url"] else item["id"]
        installed = ", ".join(sorted(item["installed"]))
        images = ", ".join(sorted(item["images"]))
        lines.append(f"| {item['severity']} | {vid} | `{item['pkg']}` | {installed} | {item['fixed']} | {images} |")
    if len(rows) > maxRows:
        lines += ["", f"{len(rows) - maxRows} more are not listed here; see the scan run reports."]
    lines += [
        "",
        "OS package fixes are usually picked up by rebuilding the images. Python, Go and Java packages need a version bump in the requirements or the Dockerfiles.",
        "",
        (f"Findings listed in any `{LABEL}` issue, open or closed, are not reported again. Close this issue once the images are fixed, or close it as not planned to ignore these findings."),
        "",
        KEYS_START,
        *sorted(keys),
        KEYS_END,
    ]
    return "\n".join(lines) + "\n"


def writeSummary(text):
    """Append text to the GitHub Actions job summary when running in Actions."""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as fd:
            fd.write(text + "\n")
    print(text)


def main():
    """Compare scan findings with earlier issues and open an issue for the new ones."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("reportdir", help="directory with Trivy JSON reports")
    parser.add_argument("--repo", required=True, help="owner/name of the repository for issues")
    parser.add_argument("--tag", default="dev", help="image tag that was scanned (for the issue text)")
    parser.add_argument("--run-url", default="", help="link to the scan run")
    parser.add_argument("--dry-run", action="store_true", help="print the issue instead of creating it")
    args = parser.parse_args()

    findings = loadFindings(args.reportdir)
    known = knownKeys(args.repo)
    newKeys = sorted(set(findings) - known)
    writeSummary(f"Fixable HIGH/CRITICAL findings: {len(findings)}, already reported: {len(set(findings) & known)}, new: {len(newKeys)}")
    if not newKeys:
        return 0

    title = f"Trivy: {len(newKeys)} new fixable HIGH/CRITICAL vulnerabilities in SiteRM {args.tag} images"
    items = [findings[key] for key in newKeys]
    maxRows = MAX_ROWS
    body = buildBody(items, newKeys, args.tag, args.run_url, maxRows)
    while len(body) > BODY_LIMIT and maxRows > 10:
        maxRows //= 2
        body = buildBody(items, newKeys, args.tag, args.run_url, maxRows)
    if args.dry_run:
        print(f"--- dry run, would create: {title}\n{body}")
        return 0
    url = gh("issue", "create", "--repo", args.repo, "--title", title, "--label", LABEL, "--body-file", "-", stdin=body).strip()
    writeSummary(f"Created {url}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
