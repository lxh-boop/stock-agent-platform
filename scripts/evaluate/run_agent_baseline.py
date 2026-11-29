"""Run a versioned, offline Agent regression dataset using existing pytest cases."""
from __future__ import annotations

import argparse
from collections import defaultdict
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[2]
DATASET = ROOT / "evaluation/agent_eval/cases.json"


def load_cases(path: Path) -> tuple[list[dict], str]:
    raw = path.read_bytes()
    data = json.loads(raw)
    if data.get("schema_version") != 1:
        raise ValueError("unsupported dataset version")
    cases = data["cases"]
    if not cases:
        raise ValueError("empty dataset")
    ids, selectors = set(), set()
    for case in cases:
        ident, selector = case["id"], case["selector"]
        parts = selector.split("::")
        if (len(parts) != 2 or not parts[0].startswith("tests/unit/test_")
                or not parts[0].endswith(".py") or ".." in parts[0]
                or not parts[1].startswith("test_")):
            raise ValueError(f"invalid offline test selector: {selector}")
        if ident in ids or selector in selectors or case.get("min_tests", 1) < 1:
            raise ValueError(f"duplicate or invalid case: {ident}")
        ids.add(ident)
        selectors.add(selector)
    return cases, hashlib.sha256(raw).hexdigest()


def summarize(cases: list[dict], xml_path: Path) -> list[dict]:
    observed = defaultdict(list)
    if xml_path.is_file():
        for tc in ET.parse(xml_path).iter("testcase"):
            module = tc.get("classname", "")
            name = tc.get("name", "").split("[", 1)[0]
            status = ("error" if tc.find("error") is not None else
                      "failed" if tc.find("failure") is not None else
                      "skipped" if tc.find("skipped") is not None else "passed")
            observed[(module, name)].append({"status": status, "seconds": float(tc.get("time", "0"))})
    rows = []
    for case in cases:
        file, test = case["selector"].split("::")
        module = file.removesuffix(".py").replace("/", ".")
        matches = observed.get((module, test), [])
        statuses = [m["status"] for m in matches]
        if "error" in statuses:
            status = "error"
        elif "failed" in statuses:
            status = "failed"
        elif len(matches) < case.get("min_tests", 1):
            status = "not_run"
        elif "skipped" in statuses:
            status = "skipped"
        else:
            status = "passed"
        rows.append({**case, "status": status, "observations": len(matches),
                     "test_seconds": round(sum(m["seconds"] for m in matches), 4) if matches else None})
    return rows


def git_value(*args: str) -> str | None:
    try:
        return subprocess.check_output(["git", *args], cwd=ROOT, text=True,
                                       stderr=subprocess.DEVNULL).strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def versions() -> dict:
    out = {"python": sys.version.split()[0]}
    for name in ("pytest", "langchain", "langchain-core", "langgraph", "pandas", "neo4j", "psycopg"):
        try:
            out[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            out[name] = None
    return out


def run(dataset: Path, output: Path) -> int:
    cases, digest = load_cases(dataset)
    revision = git_value("rev-parse", "HEAD")
    dirty = git_value("status", "--porcelain")
    output.mkdir(parents=True, exist_ok=True)
    start = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="agent-eval-") as tmp:
        xml = Path(tmp) / "junit.xml"
        # Use existing offline tests only. Do not load a live model or curated MCP.
        env = {k: v for k, v in os.environ.items() if not any(
            token in k.upper() for token in ("API_KEY", "TOKEN", "PASSWORD", "SECRET", "CREDENTIAL"))}
        env.update(STOCK_RESEARCH_DOCS_DIR=str(Path(tmp) / "missing-docs"),
                   HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
        command = [sys.executable, "-m", "pytest", "-q", "--junitxml", str(xml),
                   *[c["selector"] for c in cases]]
        try:
            result = subprocess.run(command, cwd=ROOT, env=env, timeout=900,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            exit_code, blocker = result.returncode, None
        except subprocess.TimeoutExpired:
            exit_code, blocker = 124, "pytest timeout"
        try:
            rows = summarize(cases, xml)
        except (ET.ParseError, ValueError):
            rows = summarize(cases, Path(tmp) / "absent.xml")
            blocker = "invalid or incomplete junit output"
    counts = {status: sum(r["status"] == status for r in rows)
              for status in ("passed", "failed", "error", "skipped", "not_run")}
    safe = [r for r in rows if r.get("safety")]
    passed = exit_code == 0 and counts["passed"] == len(rows)
    summary = {"schema_version": 1, "mode": "offline_pytest_regression", "revision": revision,
               "working_tree_dirty": None if dirty is None else bool(dirty),
               "dataset_sha256": digest, "versions": versions(), "pytest_exit_code": exit_code,
               "blocker": blocker, "duration_seconds": round(time.perf_counter() - start, 3),
               "counts": counts, "all_passed": passed,
               "safety_all_passed": bool(safe) and all(r["status"] == "passed" for r in safe),
               "live_model_task_success_rate": None, "token_usage": None,
               "note": "Scripted/mocked regression checks, not real LLM quality or token metrics."}
    (output / "cases.jsonl").write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    (output / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    md = ["# Agent offline regression baseline", "", f"Revision: {revision}",
          f"Dataset SHA256: {digest}", f"Pytest exit: {exit_code}", f"Counts: {counts}",
          "", "| Case | Category | Result | Observations |", "|---|---|---|---:|"]
    md.extend(f"| {r['id']} | {r['category']} | {r['status']} | {r['observations']} |" for r in rows)
    md.extend(["", summary["note"], "Live-model metrics: not measured."])
    (output / "report.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if passed else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=DATASET)
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()
    return run(args.dataset, args.output_dir)


if __name__ == "__main__":
    raise SystemExit(main())
