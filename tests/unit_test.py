#!/usr/bin/env python3
"""Fast checks with no broker: python3 tests/unit_test.py"""
import os
import sys

import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cq import review  # noqa: E402

fails = []


def check(cond, what):
    print(f"  {'ok  ' if cond else 'FAIL'} {what}")
    if not cond:
        fails.append(what)


def areas_well_formed():
    areas = yaml.safe_load(open(review.AREAS))
    bad = []
    for a in areas:
        for k in ("name", "suggest"):
            if not isinstance(a.get(k), str):
                bad.append(f"{a.get('name')}: {k}")
        for k in ("paths", "covered_by"):
            v = a.get(k)
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                bad.append(f"{a.get('name')}: {k} = {v!r}")
    check(not bad, f"prompts/areas.yaml: every name/suggest a string, paths/covered_by lists of strings {bad}")


def review_of_each_area():
    """questions() on a branch that touches each area's paths must not raise."""
    areas = yaml.safe_load(open(review.AREAS))
    spec = {"goal": "does the fix work, without breaking anything?", "acceptance": "all pass",
            "builds": {"b": {"tree": "t", "ref": "x"}, "base": {"tree": "t", "ref": "y"}},
            "tests": {"u": {"kind": "ctest", "build": "b", "compare_with": "base"}}}
    real_git = review.git
    errors = []
    try:
        for a in areas:
            f = a["paths"][0].lstrip("^").replace("\\", "") + "x.cc"
            review.git = lambda repo, *args, f=f: (f + "\n") if "--name-only" in args else ""
            try:
                review.questions(spec, {"b": ("t", "1"), "base": ("t", "0")}, lambda tree: "/nonexistent")
            except Exception as e:
                errors.append(f"{a['name']}: {e!r}")
    finally:
        review.git = real_git
    check(not errors, f"review.questions() handles a change in every area {errors}")


if __name__ == "__main__":
    areas_well_formed()
    review_of_each_area()
    print(f"\n{len(fails)} FAILED" if fails else "\nALL PASSED")
    sys.exit(1 if fails else 0)
