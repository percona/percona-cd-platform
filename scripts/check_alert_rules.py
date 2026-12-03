#!/usr/bin/env python3
"""CI gate: render every PrometheusRule template and check the rules in it.

Each addon chart under resources/addons/ is rendered with its own values.yaml,
with the addon name as release name and namespace, as the addons ApplicationSet
does. The chart dependencies are left out. The rule templates read only the
addon's own values and files, and a template that needs a subchart fails the
render.

Checks per rendered PrometheusRule:
  - label percona.com/ruler=loki: `lokitool rules lint` (LogQL syntax)
  - any other: `promtool check rules` (PromQL syntax and rule structure)
Then `promtool test rules` runs the unit tests in tests/alert-rules/<addon>/
against the rendered rule files of that addon (<PrometheusRule name>.rules.yaml).

The gate fails closed. A rule template that renders no PrometheusRule, a
PrometheusRule outside an addon templates/ folder and a tests folder without
rules of that addon all fail.

Run from the repo root: python3 scripts/check_alert_rules.py [--out DIR]
helm, promtool and lokitool must be on PATH. `just alert-rules-check` runs the
pinned versions. --out keeps the rendered rule files, which helps when writing
a unit test.
"""
import argparse
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

import yaml

ADDONS_DIR = pathlib.Path("resources/addons")
TESTS_DIR = pathlib.Path("tests/alert-rules")
SCAN_ROOTS = ("resources", "argocd-bootstrap")
RULE_KIND = re.compile(r"^kind:\s*PrometheusRule\s*$", re.MULTILINE)
RULER_LABEL = "percona.com/ruler"
REQUIRED_TOOLS = ("helm", "promtool", "lokitool")


class Report:
    """Collects the result lines and the failure count."""

    def __init__(self):
        self.failures = 0
        self.counts = {"templates": 0, "promtool": 0, "lokitool": 0, "tests": 0}

    def ok(self, subject, detail):
        print(f"  ok   [{subject}] {detail}")

    def fail(self, subject, detail, tool_output=""):
        self.failures += 1
        print(f"  FAIL [{subject}] {detail}")
        for line in tool_output.strip().splitlines()[-15:]:
            print(f"         {line}")


def run_tool(arguments, cwd=None):
    result = subprocess.run(arguments, cwd=cwd, capture_output=True, text=True, check=False)
    return result.returncode, result.stdout, result.stderr


def candidate_files():
    """Tracked and untracked files under the scan roots, ignored files left out."""
    code, stdout, stderr = run_tool(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "--", *SCAN_ROOTS]
    )
    if code != 0:
        raise SystemExit(f"git ls-files failed: {stderr.strip()}")
    return [pathlib.Path(line) for line in stdout.splitlines() if line]


def find_rule_templates(report):
    """Map each addon to its PrometheusRule templates, relative to the addon folder."""
    templates_by_addon = {}
    for path in candidate_files():
        if path.suffix not in (".yaml", ".yml", ".tpl") or not path.is_file():
            continue
        if not RULE_KIND.search(path.read_text(encoding="utf-8", errors="replace")):
            continue
        parts = path.parts
        in_addon_templates = (
            len(parts) >= 5 and parts[:2] == ADDONS_DIR.parts and parts[3] == "templates"
        )
        if not in_addon_templates:
            report.fail(str(path), "PrometheusRule outside resources/addons/<addon>/templates/")
            continue
        addon = parts[2]
        templates_by_addon.setdefault(addon, []).append(pathlib.Path(*parts[3:]))
    return templates_by_addon


def build_rules_chart(addon, rule_templates, chart_dir):
    """Copy the addon chart without its dependencies and without non-rule templates."""
    addon_dir = ADDONS_DIR / addon
    chart_dir.mkdir(parents=True)
    chart_meta = yaml.safe_load((addon_dir / "Chart.yaml").read_text(encoding="utf-8"))
    chart_meta.pop("dependencies", None)
    (chart_dir / "Chart.yaml").write_text(yaml.safe_dump(chart_meta), encoding="utf-8")
    if (addon_dir / "values.yaml").is_file():
        shutil.copy(addon_dir / "values.yaml", chart_dir / "values.yaml")
    if (addon_dir / "files").is_dir():
        shutil.copytree(addon_dir / "files", chart_dir / "files")
    helpers = [
        path.relative_to(addon_dir)
        for path in (addon_dir / "templates").rglob("_*.tpl")
    ]
    for relative_path in [*rule_templates, *helpers]:
        target = chart_dir / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(addon_dir / relative_path, target)


def render_rule_documents(addon, template, chart_dir, report):
    """Render one template with helm and return its PrometheusRule documents."""
    subject = f"{addon}/{template}"
    code, stdout, stderr = run_tool([
        "helm", "template", addon, str(chart_dir),
        "--namespace", addon,
        "--api-versions", "monitoring.coreos.com/v1",
        "--show-only", template.as_posix(),
    ])
    if code != 0:
        report.fail(subject, "helm template failed or rendered nothing", stderr)
        return []
    try:
        documents = [doc for doc in yaml.safe_load_all(stdout) if isinstance(doc, dict)]
    except yaml.YAMLError as error:
        report.fail(subject, "rendered output is not valid YAML", str(error))
        return []
    rule_documents = [doc for doc in documents if doc.get("kind") == "PrometheusRule"]
    if not rule_documents:
        report.fail(subject, "renders no PrometheusRule with the chart values.yaml")
    return rule_documents


def check_rule_document(addon, template, document, addon_out, report):
    """Write the rule groups of one PrometheusRule to a file and check it."""
    metadata = document.get("metadata") or {}
    name = metadata.get("name")
    subject = f"{addon}/{template}"
    groups = (document.get("spec") or {}).get("groups")
    if not name or not groups:
        report.fail(subject, "PrometheusRule without a name or without rule groups")
        return
    rules_file = addon_out / f"{name}.rules.yaml"
    if rules_file.exists():
        report.fail(subject, f"second PrometheusRule named {name} in this addon")
        return
    rules_file.write_text(yaml.safe_dump({"groups": groups}, sort_keys=False), encoding="utf-8")
    rule_count = sum(len(group.get("rules") or []) for group in groups)
    if (metadata.get("labels") or {}).get(RULER_LABEL) == "loki":
        checker, command = "lokitool", ["lokitool", "rules", "lint", "--dry-run", rules_file.name]
    else:
        checker, command = "promtool", ["promtool", "check", "rules", rules_file.name]
    code, stdout, stderr = run_tool(command, cwd=addon_out)
    if code != 0:
        report.fail(subject, f"{checker} rejected {rules_file.name}", stdout + stderr)
        return
    report.counts[checker] += 1
    report.ok(subject, f"{checker}: {rule_count} rules in {rules_file.name}")


def run_unit_tests(checked_addons, out_dir, report):
    """Run the promtool unit tests of each addon next to its rendered rule files."""
    if not TESTS_DIR.is_dir():
        return
    for tests_dir in sorted(path for path in TESTS_DIR.iterdir() if path.is_dir()):
        addon = tests_dir.name
        test_files = sorted(tests_dir.glob("*.yaml"))
        if addon not in checked_addons:
            report.fail(str(tests_dir), "tests for an addon that has no checked rule files")
            continue
        addon_out = out_dir / addon
        for test_file in test_files:
            subject = str(test_file)
            target = addon_out / test_file.name
            if target.exists():
                report.fail(subject, "test file name collides with a rendered rule file")
                continue
            shutil.copy(test_file, target)
            code, stdout, stderr = run_tool(["promtool", "test", "rules", target.name], cwd=addon_out)
            if code != 0:
                report.fail(subject, "promtool test rules failed", stdout + stderr)
                continue
            report.counts["tests"] += 1
            report.ok(subject, "promtool test rules")


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=pathlib.Path, help="keep the rendered rule files in this folder")
    arguments = parser.parse_args()

    if not ADDONS_DIR.is_dir():
        raise SystemExit(f"run from the repo root (no {ADDONS_DIR})")
    missing_tools = [tool for tool in REQUIRED_TOOLS if shutil.which(tool) is None]
    if missing_tools:
        raise SystemExit(f"missing on PATH: {', '.join(missing_tools)} (run `just alert-rules-check`)")

    report = Report()
    print("alert rules check:")
    with tempfile.TemporaryDirectory(prefix="alert-rules-") as scratch:
        scratch_dir = pathlib.Path(scratch)
        out_dir = arguments.out.resolve() if arguments.out else scratch_dir / "out"
        templates_by_addon = find_rule_templates(report)
        if not templates_by_addon:
            report.fail(str(ADDONS_DIR), "no PrometheusRule template found")
        for addon in sorted(templates_by_addon):
            rule_templates = sorted(templates_by_addon[addon])
            addon_out = out_dir / addon
            if addon_out.exists():
                shutil.rmtree(addon_out)
            addon_out.mkdir(parents=True)
            chart_dir = scratch_dir / "charts" / addon
            build_rules_chart(addon, rule_templates, chart_dir)
            for template in rule_templates:
                report.counts["templates"] += 1
                for document in render_rule_documents(addon, template, chart_dir, report):
                    check_rule_document(addon, template, document, addon_out, report)
        run_unit_tests(set(templates_by_addon), out_dir, report)

    counts = report.counts
    summary = (
        f"{counts['templates']} rule templates, {counts['promtool']} promtool checks, "
        f"{counts['lokitool']} lokitool checks, {counts['tests']} unit test files"
    )
    if report.failures:
        print(f"FAIL: {report.failures} failures ({summary})")
        return 1
    print(f"PASS: {summary}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
