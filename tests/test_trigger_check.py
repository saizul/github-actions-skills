import json

import pytest

from conftest import load_script, run_script

tc = load_script("workflow-speed", "trigger_check.py")
SCRIPT = "trigger_check.py"


@pytest.mark.parametrize(
    ("pattern", "value", "expected"),
    [
        ("*", "main", True),
        ("*", "feature/x", False),
        ("**", "feature/x", True),
        ("feature/*", "feature/login", True),
        ("feature/*", "feature/a/b", False),
        ("releases/**", "releases/1.0/hotfix", True),
        ("docs/**", "docs/guide/intro.md", True),
        ("**/docs/**", "docs/intro.md", True),
        ("**/docs/**", "a/b/docs/intro.md", True),
        ("**.js", "src/app/index.js", True),
        ("*.js", "src/app.js", False),
        ("**/*.md", "README.md", True),
        ("v[12].[0-9]+.[0-9]+", "v1.10.3", True),
        ("v[12].[0-9]+.[0-9]+", "v3.0.0", False),
        ("*.jsx?", "app.js", True),
        ("*.jsx?", "app.jsx", True),
        ("\\*.md", "*.md", True),
        ("\\*.md", "a.md", False),
    ],
)
def test_pattern_to_regex(pattern, value, expected):
    assert bool(tc.pattern_to_regex(pattern).match(value)) is expected


def test_negation_last_match_wins():
    pats = ["releases/**", "!releases/**-alpha", "releases/keep-alpha"]
    assert tc.matches(pats, "releases/1.0")
    assert not tc.matches(pats, "releases/1.0-alpha")
    assert tc.matches(pats, "releases/keep-alpha")


def wf(on):
    return {"name": "CI", "on": on, "jobs": {}}


def test_event_not_listed():
    res = tc.evaluate(wf({"push": None}), "pull_request", ["a.py"], "main", None, "main")
    assert not res["runs"] and "not in on" in res["reasons"][0]


def test_string_and_list_triggers():
    assert tc.evaluate(wf("push"), "push", [], "dev", None, None)["runs"]
    assert tc.evaluate(wf(["push", "pull_request"]), "pull_request", ["x"], "main", None, "main")["runs"]


def test_push_branch_filters():
    on = {"push": {"branches": ["main", "releases/**"]}}
    assert tc.evaluate(wf(on), "push", ["a"], "releases/2.0", None, None)["runs"]
    assert not tc.evaluate(wf(on), "push", ["a"], "feature/x", None, None)["runs"]
    ignore = {"push": {"branches-ignore": ["dependabot/**"]}}
    assert not tc.evaluate(wf(ignore), "push", ["a"], "dependabot/npm/x", None, None)["runs"]
    assert tc.evaluate(wf(ignore), "push", ["a"], "main", None, None)["runs"]


def test_tags_only_skips_branch_push_and_ignores_paths_for_tags():
    on = {"push": {"tags": ["v*"], "paths": ["src/**"]}}
    res = tc.evaluate(wf(on), "push", ["docs/a.md"], "main", None, None)
    assert not res["runs"] and "only tags" in res["reasons"][0]
    res = tc.evaluate(wf(on), "push", ["docs/a.md"], "main", "v1.2.0", None)
    assert res["runs"] and any("not evaluated for tag" in r for r in res["reasons"])
    assert not tc.evaluate(wf(on), "push", [], "main", "release-1", None)["runs"]


def test_paths_and_paths_ignore():
    on = {"push": {"paths": ["src/**", "!src/**/*.md"]}}
    assert tc.evaluate(wf(on), "push", ["src/a/b.py"], "main", None, None)["runs"]
    assert not tc.evaluate(wf(on), "push", ["src/a/README.md"], "main", None, None)["runs"]
    ign = {"push": {"paths-ignore": ["docs/**", "**.md"]}}
    assert not tc.evaluate(wf(ign), "push", ["docs/x.txt", "README.md"], "main", None, None)["runs"]
    res = tc.evaluate(wf(ign), "push", ["docs/x.txt", "app.py"], "main", None, None)
    assert res["runs"] and res["matched_files"] == ["app.py"]


def test_pull_request_base_branch_and_required_check_warning():
    on = {"pull_request": {"branches": ["main"], "paths": ["src/**"]}}
    assert not tc.evaluate(wf(on), "pull_request", ["src/a"], "x", None, "develop")["runs"]
    res = tc.evaluate(wf(on), "pull_request", ["docs/a.md"], "x", None, "main")
    assert not res["runs"]
    assert any("required status check" in w for w in res["warnings"])
    res = tc.evaluate(wf(on), "pull_request", ["src/a"], "x", None, None)
    assert res["runs"] and any("--base not given" in w for w in res["warnings"])


def test_diff_limit_warning():
    on = {"pull_request": {"paths": ["src/**"]}}
    files = [f"src/f{i}.py" for i in range(301)]
    res = tc.evaluate(wf(on), "pull_request", files, "x", None, "main")
    assert any("at most 300" in w for w in res["warnings"])


def test_config_problems():
    on = {
        "push": {"branches": ["refs/heads/main"], "branches-ignore": ["x"]},
        "pull_request": {"paths-ignore": ["!docs/**"]},
    }
    probs = tc.evaluate(wf(on), "push", [], "main", None, None)["problems"]
    assert any("cannot be used together" in p for p in probs)
    assert any("refs/heads" in p for p in probs)
    assert any("not supported in *-ignore" in p for p in probs)


def test_yaml_on_key_is_handled():
    data = tc.load_workflow("on:\n  push:\n    branches: [main]\njobs: {}\n")
    assert "push" in tc.trigger_map(data)


def write(tmp_path, name, text):
    d = tmp_path / ".github" / "workflows"
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_text(text)
    return d


def test_cli_text_and_json(tmp_path):
    d = write(tmp_path, "ci.yml", "name: CI\non:\n  pull_request:\n    paths: ['src/**']\njobs: {}\n")
    write(tmp_path, "docs.yml", "name: Docs\non:\n  pull_request:\n    paths: ['docs/**']\njobs: {}\n")
    r = run_script("workflow-speed", SCRIPT, str(d), "--base", "main", stdin="./src/app.py\n")
    assert r.returncode == 0, r.stderr
    assert "RUN   " in r.stdout and "SKIP  " in r.stdout and "required status check" in r.stdout
    r = run_script("workflow-speed", SCRIPT, str(d), "--json", stdin="src/app.py\n")
    data = json.loads(r.stdout)
    runs = {wf_name(w["file"]): w["runs"] for w in data["workflows"]}
    assert runs == {"ci.yml": True, "docs.yml": False}
    files = tmp_path / "changed.txt"
    files.write_text("docs/a.md\n")
    r = run_script("workflow-speed", SCRIPT, str(d / "docs.yml"), "--files", str(files), "--expect", "run", stdin="")
    assert r.returncode == 0
    r = run_script("workflow-speed", SCRIPT, str(d / "ci.yml"), "--files", str(files), "--expect", "run", stdin="")
    assert r.returncode == 1


def wf_name(p):
    return p.replace("\\", "/").rsplit("/", 1)[-1]


def test_cli_problems_and_errors(tmp_path):
    d = write(tmp_path, "bad.yml", "on:\n  push:\n    branches: [main]\n    branches-ignore: [x]\njobs: {}\n")
    r = run_script("workflow-speed", SCRIPT, str(d), "--event", "push", stdin="")
    assert r.returncode == 1 and "cannot be used together" in r.stdout
    write(tmp_path, "broken.yml", "on: [push\n")
    r = run_script("workflow-speed", SCRIPT, str(d / "broken.yml"), "--event", "push", stdin="")
    assert r.returncode == 1 and "cannot parse" in r.stdout
    r = run_script("workflow-speed", SCRIPT, str(tmp_path / "missing.yml"), stdin="")
    assert r.returncode == 2


def test_help():
    r = run_script("workflow-speed", SCRIPT, "--help")
    assert r.returncode == 0 and "pull request" in r.stdout
