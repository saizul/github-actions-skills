#!/usr/bin/env python3
"""Predict which GitHub Actions workflows run for a push or pull request, offline.

Evaluates each workflow's `on:` filters the way GitHub does:
  branches / branches-ignore, tags / tags-ignore, paths / paths-ignore
  pattern syntax: *  (no '/'), ** (anything), ?  and + (applied to the preceding
  character), [a-z] classes, a leading ! in branches/tags/paths negates, later
  patterns override earlier ones, \\ escapes a special character
  push to a branch with only tags filters (or vice versa) does not run; path filters
  are not evaluated for tag pushes; pull_request branch filters match the BASE branch

Also reports filter mistakes GitHub rejects or that silently never match (branches and
branches-ignore on the same event, refs/heads/ prefixes) and warns when a pull_request
workflow with path filters is skipped: if one of its jobs is a required status check,
the pull request waits for it forever.

Changed files come from --files FILE or stdin, one path per line, e.g.
  git diff --name-only origin/main...HEAD | python3 trigger_check.py .github/workflows \\
      --event pull_request --base main

Read-only and offline. Needs PyYAML (pip install pyyaml).
Exit codes: 0 = ok, 1 = filter configuration problems found (or --expect not met), 2 = error.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

PR_EVENTS = {"pull_request", "pull_request_target"}
SUPPORTED_EVENTS = {"push"} | PR_EVENTS
DIFF_FILE_LIMIT = 300


def load_workflow(text: str):
    try:
        import yaml
    except ImportError:
        print("error: PyYAML is required: pip install pyyaml", file=sys.stderr)
        raise SystemExit(2) from None
    data = yaml.safe_load(text)
    if isinstance(data, dict) and True in data and "on" not in data:
        data["on"] = data.pop(True)  # YAML 1.1 reads a bare `on` key as boolean true
    return data


def trigger_map(wf) -> dict:
    on = wf.get("on") if isinstance(wf, dict) else None
    if isinstance(on, str):
        return {on: {}}
    if isinstance(on, list):
        return {str(x): {} for x in on}
    if isinstance(on, dict):
        return {str(k): (v if isinstance(v, dict) else {}) for k, v in on.items()}
    return {}


def pattern_to_regex(pattern: str) -> re.Pattern:
    """Translate a GitHub filter pattern into an anchored regular expression."""
    out: list[str] = []
    i = 0
    n = len(pattern)
    while i < n:
        c = pattern[i]
        if c == "\\" and i + 1 < n:
            out.append(re.escape(pattern[i + 1]))
            i += 2
        elif pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c in "?+":
            # zero-or-one / one-or-more of the preceding character, as in regex
            out.append(c if out else re.escape(c))
            i += 1
        elif c == "[":
            end = pattern.find("]", i + 1)
            if end == -1:
                out.append(re.escape(c))
                i += 1
            else:
                out.append("[" + pattern[i + 1 : end].replace("\\", "\\\\") + "]")
                i = end + 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile("".join(out) + r"\Z")


def as_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (str, int, float)):
        return [str(value)]
    return [str(v) for v in value]


def matches(patterns: list[str], value: str, allow_negation: bool = True) -> bool:
    """True if value is included by the ordered pattern list (last match wins)."""
    included = False
    for pat in patterns:
        negated = allow_negation and pat.startswith("!")
        body = pat[1:] if negated else pat
        if pattern_to_regex(body).match(value):
            included = not negated
    return included


def config_problems(event: str, cfg: dict) -> list[str]:
    problems = []
    for a, b in (("branches", "branches-ignore"), ("tags", "tags-ignore"), ("paths", "paths-ignore")):
        if a in cfg and b in cfg:
            problems.append(f"on.{event}: '{a}' and '{b}' cannot be used together; use '{a}' with '!' patterns")
    for key in ("branches", "branches-ignore", "tags", "tags-ignore"):
        for pat in as_list(cfg.get(key)):
            if pat.lstrip("!").startswith("refs/"):
                problems.append(
                    f"on.{event}.{key}: '{pat}' never matches; use the short name without refs/heads/ or refs/tags/"
                )
    for key in ("branches-ignore", "tags-ignore", "paths-ignore"):
        for pat in as_list(cfg.get(key)):
            if pat.startswith("!"):
                problems.append(f"on.{event}.{key}: '!' is not supported in *-ignore filters ('{pat}')")
    return problems


def ref_filter(cfg: dict, kind: str, name: str) -> tuple[bool, str]:
    inc, exc = ("branches", "branches-ignore") if kind == "branch" else ("tags", "tags-ignore")
    other = ("tags", "tags-ignore") if kind == "branch" else ("branches", "branches-ignore")
    if inc in cfg:
        if matches(as_list(cfg[inc]), name):
            return True, f"{kind} '{name}' matches {inc}"
        return False, f"{kind} '{name}' does not match {inc}"
    if exc in cfg:
        if matches(as_list(cfg[exc]), name, allow_negation=False):
            return False, f"{kind} '{name}' matches {exc}"
        return True, f"{kind} '{name}' not in {exc}"
    if any(k in cfg for k in other):
        return False, f"only {'/'.join(k for k in other if k in cfg)} filters are set, so a {kind} push does not run"
    return True, f"no {kind} filter"


def path_filter(cfg: dict, files: list[str]) -> tuple[bool, str, list[str]]:
    if "paths" in cfg:
        pats = as_list(cfg["paths"])
        hit = [f for f in files if matches(pats, f)]
        if hit:
            return True, f"{len(hit)} changed file(s) match paths", hit
        return False, "no changed file matches paths", []
    if "paths-ignore" in cfg:
        pats = as_list(cfg["paths-ignore"])
        hit = [f for f in files if not matches(pats, f, allow_negation=False)]
        if hit:
            return True, f"{len(hit)} changed file(s) not covered by paths-ignore", hit
        return False, "every changed file matches paths-ignore", []
    return True, "no path filter", []


def evaluate(wf, event: str, files: list[str], branch: str | None, tag: str | None, base: str | None) -> dict:
    triggers = trigger_map(wf)
    result: dict = {"runs": False, "reasons": [], "matched_files": [], "warnings": [], "problems": []}
    for ev, cfg in triggers.items():
        if ev in SUPPORTED_EVENTS:
            result["problems"] += config_problems(ev, cfg)
    if event not in triggers:
        result["reasons"].append(f"'{event}' is not in on:")
        return result
    cfg = triggers[event]
    has_paths = "paths" in cfg or "paths-ignore" in cfg
    if event == "push":
        kind, name = ("tag", tag) if tag else ("branch", branch)
        ok, why = ref_filter(cfg, kind, name or "")
        result["reasons"].append(why)
        if not ok:
            return result
        if kind == "tag":
            if has_paths:
                result["reasons"].append("path filters are not evaluated for tag pushes")
            result["runs"] = True
            return result
    elif base:
        ok, why = ref_filter({k: v for k, v in cfg.items() if k.startswith("branches")}, "branch", base)
        result["reasons"].append(why.replace("branch '", "base branch '"))
        if not ok:
            return result
    elif "branches" in cfg or "branches-ignore" in cfg:
        result["warnings"].append("branch filters present but --base not given; assumed to match")
    ok, why, hit = path_filter(cfg, files)
    result["reasons"].append(why)
    result["matched_files"] = hit[:20]
    if has_paths and len(files) > DIFF_FILE_LIMIT:
        result["warnings"].append(
            f"{len(files)} changed files: GitHub evaluates path filters on at most {DIFF_FILE_LIMIT}, "
            "so the real result can differ"
        )
    if has_paths and not files:
        result["warnings"].append("no changed files given; path filters evaluated against an empty diff")
    result["runs"] = ok
    if not ok and event in PR_EVENTS:
        result["warnings"].append(
            "skipped by path filters: if a job here is a required status check, the pull request stays "
            "pending forever (use a paths-filter job or a same-named no-op job instead)"
        )
    if cfg.get("types") and event in PR_EVENTS:
        result["reasons"].append(f"only for activity types {as_list(cfg['types'])}")
    return result


def collect(paths: list[str]) -> list[Path]:
    found: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            found += sorted(x for x in p.iterdir() if x.suffix in (".yml", ".yaml"))
        elif p.is_file():
            found.append(p)
        else:
            print(f"error: {raw} not found", file=sys.stderr)
            raise SystemExit(2)
    return found


def read_files(source: str | None) -> list[str]:
    if source and source != "-":
        text = Path(source).read_text(encoding="utf-8")
    elif source == "-" or not sys.stdin.isatty():
        text = sys.stdin.read()
    else:
        text = ""
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line:
            out.append(line[2:] if line.startswith("./") else line)
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="Predict which GitHub Actions workflows run for a push or pull request (offline).",
        epilog="Changed files: --files FILE, or pipe `git diff --name-only BASE...HEAD` on stdin.",
    )
    p.add_argument("workflows", nargs="*", default=[".github/workflows"], help="workflow files or directories")
    p.add_argument("--event", choices=sorted(SUPPORTED_EVENTS), default="pull_request")
    p.add_argument("--branch", default="main", help="pushed branch (push events), default main")
    p.add_argument("--tag", help="pushed tag (push events); overrides --branch")
    p.add_argument("--base", help="base branch of the pull request (pull_request events)")
    p.add_argument("--files", help="file with changed paths, one per line ('-' = stdin)")
    p.add_argument("--expect", choices=["run", "skip"], help="exit 1 unless every workflow given would run/skip")
    p.add_argument("--json", action="store_true", help="print JSON")
    args = p.parse_args(argv)

    files = read_files(args.files)
    results = []
    for path in collect(args.workflows):
        try:
            wf = load_workflow(path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001 - report any YAML error per file
            results.append({"file": str(path), "error": f"cannot parse: {exc}"})
            continue
        res = evaluate(wf, args.event, files, args.branch, args.tag, args.base)
        res["file"] = str(path)
        res["name"] = (wf or {}).get("name", path.stem) if isinstance(wf, dict) else path.stem
        results.append(res)

    problems = sum(len(r.get("problems", [])) + (1 if "error" in r else 0) for r in results)
    expect_failed = bool(args.expect) and any("error" not in r and r["runs"] != (args.expect == "run") for r in results)
    if args.json:
        print(json.dumps({"event": args.event, "changed_files": len(files), "workflows": results}, indent=2))
    else:
        ref = f"tag {args.tag}" if args.tag else (f"base {args.base}" if args.event in PR_EVENTS else args.branch)
        print(f"Trigger check: {args.event} ({ref or 'any base'}), {len(files)} changed file(s)\n")
        for r in results:
            if "error" in r:
                print(f"ERROR {r['file']}: {r['error']}")
                continue
            print(f"{'RUN ' if r['runs'] else 'SKIP'}  {r['file']} ({r['name']})")
            for why in r["reasons"]:
                print(f"      - {why}")
            for f in r["matched_files"][:5]:
                print(f"        e.g. {f}")
            for w in r["warnings"]:
                print(f"      ! {w}")
            for prob in r["problems"]:
                print(f"      x {prob}")
        if problems:
            print(f"\n{problems} filter problem(s)")
    return 1 if problems or expect_failed else 0


if __name__ == "__main__":
    sys.exit(main())
