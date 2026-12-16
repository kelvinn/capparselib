#!/usr/bin/env python3
"""Risk rules for the pull request review gate (.github/workflows/review.yml).

Fixed rules can mark a PR high risk. Claude's rating can only raise it, never lower it.

    review_policy.py rules    # writes rules.json from the PR event and local git
    review_policy.py verdict  # combines rules.json with Claude's answer; exit 1 blocks the merge

Standard library only. This file is run from the base branch, never from the PR.
"""

import json
import os
import re
import subprocess
import sys

MAX_CHANGED_LINES = 5000
DEPENDABOT = "dependabot[bot]"
FIX_TRAILER = re.compile(r"^CI-Fix-Attempt: \d+", re.MULTILINE)
COMMENT_MARKER = "<!-- claude-review -->"

LOCKFILE = re.compile(
    r"(^|/)(package-lock\.json|npm-shrinkwrap\.json|yarn\.lock|pnpm-lock\.yaml|bun\.lockb?|"
    r"go\.sum|poetry\.lock|uv\.lock|Pipfile\.lock|Package\.resolved|Cargo\.lock)$"
)

# (label, pattern). Matched case-insensitively against every changed path, old and new.
SENSITIVE_PATHS = [
    ("GitHub Actions or repository automation", r"^\.github/"),
    ("agent instructions", r"^\.claude/"),
    ("agent instructions", r"(^|/)(CLAUDE(\.local)?\.md|AGENTS\.md|SKILL\.md)$|^\.codex/|(^|/)\.mcp\.json$"),
    ("auth, session or secrets", r"auth|session|secret|credential|passw|token|(^|/)\.env"),
    ("security scan config", r"^security/|(^|/)\.(gitleaks|semgrep)"),
    ("deployment or infrastructure", r"(^|/)(Dockerfile|docker-compose[^/]*|fly[^/]*\.toml|vercel\.json|wrangler\.(toml|jsonc?))$|^infra/"),
    ("database migration", r"(^|/)migrations?/"),
    ("payments", r"payment|billing|stripe"),
]

TEST_OR_CHECK_CONFIG = re.compile(
    r"(^|/)(tests?|__tests__)/|_test\.(py|go)$|\.(test|spec)\.[cm]?[jt]sx?$|"
    r"^security/|(^|/)(pyproject\.toml|setup\.cfg|tox\.ini|\.eslintrc[^/]*|eslint\.config\.[cm]?js)$",
    re.IGNORECASE,
)

# The publish job releases to PyPI whenever setup.py carries a version with no tag yet.
VERSION_LINE = re.compile(r"^[+-]\s*version\s*=", re.MULTILINE)

# `uses: owner/name@ref # comment`. Group 1 is "+" or "-", group 2 is the action.
USES_LINE = re.compile(r"^([+-])\s*(?:-\s+)?uses:\s*([\w./-]+)@[\w.-]+(?:\s+#.*)?\s*$")


def is_workflow_path(path):
    return path.startswith((".github/workflows/", ".github/actions/"))


def only_version_bumps(patch):
    """True when a one-file patch only moves existing actions to another version.

    Every removed `uses:` line must pair with an added one for the same action. A new action, a
    renamed action or any other kind of change makes this False.
    """
    added, removed = [], []
    in_hunk = False
    for line in patch.splitlines():
        if line.startswith("@@"):
            in_hunk = True
        elif line.startswith("diff --git"):
            in_hunk = False
        elif in_hunk and line.startswith(("+", "-")):
            match = USES_LINE.match(line)
            if not match:
                return False
            (added if match.group(1) == "+" else removed).append(match.group(2))
    return bool(added) and sorted(added) == sorted(removed)


def parse_numstat(raw):
    """Parses `git diff --numstat -z --no-renames`. Binary files count as 0 lines."""
    files = []
    for record in raw.split("\0"):
        if not record:
            continue
        added, deleted, path = record.split("\t", 2)
        lines = (0 if added == "-" else int(added)) + (0 if deleted == "-" else int(deleted))
        files.append((path, lines))
    return files


OWNER = "kelvinn"


def is_owner_pr(pr_author, commits):
    """True when the PR and every commit are the owner's. Claude's commits go out under the owner's login."""
    return pr_author == OWNER and bool(commits) and all(
        (c.get("author") or {}).get("login") == OWNER for c in commits
    )


def is_genuine_dependabot(pr_author, commits):
    return pr_author == DEPENDABOT and bool(commits) and all(
        (c.get("author") or {}).get("login") == DEPENDABOT
        and c.get("commit", {}).get("verification", {}).get("verified") is True
        for c in commits
    )


def has_major_bump(title, messages):
    """Returns True or False, or None when there is no version evidence at all."""
    text = "\n".join([title, *messages])
    update_types = re.findall(r"update-type:\s*version-update:semver-(\w+)", text)
    pairs = re.findall(r"\bfrom v?(\d+)[^\s]*\s+to v?(\d+)", text)
    if "major" in update_types or any(old != new for old, new in pairs):
        return True
    if update_types or pairs:
        return False
    return None


def rule_reasons(*, pr_author, head_ref, title, files, commits, patch_for, fix_files):
    """The fixed rules. A non-empty result means high risk.

    files: [(path, changed_lines)]; patch_for: path -> patch text; fix_files: paths touched by fix commits.
    """
    reasons = []

    total = sum(lines for path, lines in files if not LOCKFILE.search(path))
    if total > MAX_CHANGED_LINES:
        reasons.append(f"{total} changed lines (limit {MAX_CHANGED_LINES}, lockfiles excluded)")

    owner = is_owner_pr(pr_author, commits)
    trusted = is_genuine_dependabot(pr_author, commits) or owner
    for path, _ in files:
        if trusted and is_workflow_path(path) and only_version_bumps(patch_for(path)):
            continue  # moving an action already in use to a new version is low risk when Dependabot or the owner did it
        for label, pattern in SENSITIVE_PATHS:
            if owner and label == "GitHub Actions or repository automation":
                continue  # the owner's own workflow changes are not high risk
            if re.search(pattern, path, re.IGNORECASE):
                reasons.append(f"{label}: `{path}`")
                break

    if any(path == "setup.py" for path, _ in files) and VERSION_LINE.search(patch_for("setup.py")):
        reasons.append("changes the version in setup.py, which publishes a release to PyPI")

    if head_ref.startswith(("claude/issue-", "autofix/")):
        reasons.append("built from issue text or production error data")

    if pr_author == DEPENDABOT:
        # Major bumps are allowed: the other checks and Claude's review still apply.
        # Only a bump whose versions cannot be read blocks.
        if has_major_bump(title, [c.get("commit", {}).get("message", "") for c in commits]) is None:
            reasons.append("could not tell which dependency versions changed")

    for path in fix_files:
        if TEST_OR_CHECK_CONFIG.search(path):
            reasons.append(f"an automated fix changed a test or check config: `{path}`")

    return reasons


def decide(reasons, answer):
    """Combines the rule reasons with Claude's structured answer. Anything unreadable blocks."""
    try:
        data = json.loads(answer or "")
        claude_risk = data["risk"]
        if claude_risk not in ("low", "medium", "high"):
            raise ValueError(claude_risk)
        bugs = [
            {"file": str(b["file"]), "line": b.get("line"), "description": str(b["description"])}
            for b in data.get("blocking_bugs", [])
        ]
        notes = [str(r) for r in data.get("reasons", [])]
        summary = str(data.get("summary", ""))
    except (ValueError, KeyError, TypeError, AttributeError):
        return {
            "passed": False, "reviewed": False, "fixable": False,
            "risk": "high" if reasons else "unknown",
            "rule_reasons": reasons, "reasons": [], "bugs": [],
            "summary": "Claude did not return a review, so this PR is blocked. Re-run the Review workflow.",
        }

    risk = "high" if reasons else claude_risk
    return {
        "passed": risk != "high" and not bugs,
        "reviewed": True,
        # The fix workflow may repair bugs, but never tries to talk down a high rating.
        "fixable": bool(bugs) and risk != "high",
        "risk": risk,
        "rule_reasons": reasons,
        "reasons": notes,
        "bugs": bugs,
        "summary": summary,
    }


def comment_body(verdict, head_sha):
    def quiet(text):
        return text.replace("@", "@​")  # model text must not ping anyone

    result = "✅ passed" if verdict["passed"] else "❌ blocked"
    lines = [COMMENT_MARKER, f"### Review: {result}, {verdict['risk']} risk", f"Commit `{head_sha[:7]}`", ""]
    if verdict["summary"]:
        lines += [quiet(verdict["summary"]), ""]
    if verdict["rule_reasons"]:
        lines += ["**High risk by rule**"] + [f"- {r}" for r in verdict["rule_reasons"][:20]] + [""]
    if verdict["reasons"]:
        lines += ["**Claude's notes**"] + [f"- {quiet(r)}" for r in verdict["reasons"]] + [""]
    if verdict["bugs"]:
        lines += ["**Blocking bugs**"]
        lines += [f"- `{b['file']}:{b['line']}` {quiet(b['description'])}" for b in verdict["bugs"]]
        lines += [""]
    if verdict["risk"] == "high":
        lines.append("A person has to merge this one.")
    return "\n".join(lines) + "\n"


def git(*args):
    return subprocess.run(
        ["git", *args], check=True, capture_output=True, text=True, errors="replace"
    ).stdout


def run_rules(out_dir):
    pr = json.loads(os.environ["PR_JSON"])
    base, head = pr["base"]["sha"], pr["head"]["sha"]
    span = f"{base}...{head}"
    diff = ("diff", "--no-renames", "--no-ext-diff", "--no-textconv")

    with open(os.path.join(out_dir, "commits.json")) as f:
        commits = [c for page in json.load(f) for c in page]

    fix_files = []
    for c in commits:
        if FIX_TRAILER.search(c["commit"]["message"]):
            fix_files += git("show", "--no-renames", "--name-only", "--format=", c["sha"]).split("\n")

    files = parse_numstat(git(*diff, "--numstat", "-z", span))
    reasons = rule_reasons(
        pr_author=pr["user"]["login"],
        head_ref=pr["head"]["ref"],
        title=pr["title"],
        files=files,
        commits=commits,
        patch_for=lambda path: git(*diff, span, "--", path),
        fix_files=[p for p in fix_files if p],
    )
    if len(commits) >= 250:  # the API stops here, so later commits are unseen
        reasons.append("250 or more commits")

    # The diff Claude reads. Lockfile hunks are noise.
    readable = [path for path, _ in files if not LOCKFILE.search(path)]
    patch = git(*diff, span, "--", *readable) if readable else ""
    limit = 400_000
    if len(patch) > limit:
        reasons.append("diff too large to review in full")
        patch = patch[:limit] + "\n[diff truncated]\n"
    with open(os.path.join(out_dir, "pr.diff"), "w") as f:
        f.write(patch)
    with open(os.path.join(out_dir, "rules.json"), "w") as f:
        json.dump(reasons, f)
    print("\n".join(f"high risk: {r}" for r in reasons) or "no fixed rule matched")


def run_verdict(out_dir):
    pr = json.loads(os.environ["PR_JSON"])
    try:
        with open(os.path.join(out_dir, "rules.json")) as f:
            reasons = json.load(f)
    except OSError:
        reasons = ["the risk rules did not run"]
    verdict = decide(reasons, os.environ.get("ANSWER"))
    verdict.update(pr=pr["number"], head_sha=pr["head"]["sha"])
    with open(os.path.join(out_dir, "review-verdict.json"), "w") as f:
        json.dump(verdict, f, indent=2)
    with open(os.path.join(out_dir, "comment.md"), "w") as f:
        f.write(comment_body(verdict, pr["head"]["sha"]))
    return 0 if verdict["passed"] else 1


def main(argv):
    out_dir = os.environ["REVIEW_DIR"]
    if argv[1:] == ["rules"]:
        run_rules(out_dir)
        return 0
    if argv[1:] == ["verdict"]:
        return run_verdict(out_dir)
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
