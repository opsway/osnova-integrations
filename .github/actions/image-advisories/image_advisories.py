"""Opens one issue per pinned product that a published high or critical advisory covers, and closes it once none does.

    image_advisories.py compose.yaml app/Dockerfile ...

Where an image's advisories come from is SOURCES: the project's own on GitHub, or OSV's Bitnami list, which says each
release line's fixed version. An image that isn't in SOURCES fails the run, and so does an image line in any other form
than PINNED: none is skipped unseen. Images of one product at one version (Zitadel and its login app) share an issue. An
OSV flaw with no fix yet in the pinned release line opens none: there is no version to move to.

The issues are this repository's, labelled `security`, and carry MARK: the check touches no issue without it. When an
image's advisories change, its issue is closed and a new one opened, since only an opened issue is news to whoever
watches. A run that fails opens one too, and the next good run closes it.
"""

import json
import os
import re
import subprocess
import sys
import urllib.request
from pathlib import Path
from typing import NamedTuple

LABEL = "security"
SERIOUS = ("high", "critical")
FAILED = "Security: the daily image check failed"
MARK = "<!-- image-advisories -->"  # in the body of each issue the check opens


class Source(NamedTuple):
    product: str
    where: str  # "github" (the project's own advisories) or "osv"
    name: str  # the repository, or the package in OSV's Bitnami list
    variable: str = ""  # the image's variable holding its version, when the tag has only a release line
    line: int = 1  # how many numbers name a release line: 3.13 for Python, 17 for Postgres
    flawed: str = ""  # osv: a version with known flaws. OSV answers a name it doesn't know as it does "no flaws"


ZITADEL = Source("Zitadel", "github", "zitadel/zitadel")
SOURCES = {
    "ghcr.io/zitadel/zitadel": ZITADEL,
    "ghcr.io/zitadel/zitadel-login": ZITADEL,
    "ghcr.io/astral-sh/uv": Source("uv", "github", "astral-sh/uv"),
    "caddy": Source("Caddy", "github", "caddyserver/caddy"),
    "postgres": Source("PostgreSQL", "osv", "postgresql", flawed="17.0"),
    "python": Source("Python", "osv", "python", "PYTHON_VERSION", 2, flawed="3.13.0"),
    "node": Source("Node.js", "osv", "node", "NODE_VERSION", flawed="24.0.0"),
}

# A line that names an image, in any form, and what it names: `FROM`, a compose file's `image:`, or the image or build
# stage that `COPY --from=` and `RUN --mount=…,from=` take files from.
IMAGE_LINE = re.compile(
    r"""^\s*from\s+(\S*)|(?:^|[\s{,"'-])image["']?\s*:\s*(\S*)|(?:--|[,=])from=([^\s,]*)""", re.IGNORECASE)
STAGE = re.compile(r"^\s*from\s.*\sas\s+(\S+)\s*$", re.IGNORECASE)
PINNED = re.compile(r"\s*(?:image:|FROM)\s+([^:@\s]+:[^@\s]+@sha256:[0-9a-f]{64})(?:\s|$)")
VERSION = r"v?\.?(\d+(?:\.\d+)*)(?:-rc\.\d+)?"
# ">= 4.0.0, <= 4.20.2", "4.0.0 - 4.19.4", "< 2.11.5" or "2.57.0".
INTERVAL = re.compile(rf"(?:>=\s*{VERSION}\s*,\s*)?(<=|<)\s*{VERSION}|{VERSION}\s*-\s*{VERSION}|{VERSION}")


def number(version: str) -> tuple[int, ...]:
    parts = [int(p) for p in version.split(".")]
    return tuple(parts + [0] * (3 - len(parts)))


def numbers(text: str | None) -> list[tuple[int, ...]]:
    return [number(v) for v in re.findall(VERSION, text or "")]


def dotted(version: tuple[int, ...]) -> str:
    return ".".join(map(str, version))


def in_range(pinned: tuple[int, ...], text: str) -> bool | None:
    """Whether a range as projects write them holds the version; None when it isn't one of the forms they use."""
    if re.sub(r"[\s,]", "", INTERVAL.sub("", text)) or not INTERVAL.search(text):
        return None
    for low, below, high, first, last, only in INTERVAL.findall(text):
        if below:
            top = number(high)
            if (not low or number(low) <= pinned) and (pinned < top or (below == "<=" and pinned == top)):
                return True
        elif first:
            if number(first) <= pinned <= number(last):
                return True
        elif number(only) == pinned:
            return True
    return False


def covers(pinned: tuple[int, ...], affected: str | None, patched: str | None) -> bool:
    """Whether a GitHub advisory's range and patched versions leave the pinned version flawed."""
    fixes = numbers(patched)
    if any(fix[:2] == pinned[:2] and fix <= pinned for fix in fixes):
        return False
    held = in_range(pinned, affected or "")
    # A range in words: flawed until the pinned version reaches a fix.
    return (not fixes or pinned < max(fixes)) if held is None else held


def from_github(source: Source, pinned: tuple[int, ...]) -> list[dict]:
    found = []
    for advisory in gh_json("api", "--paginate", f"repos/{source.name}/security-advisories?state=published&per_page=100"):
        flawed = [v for v in advisory["vulnerabilities"]
                  if covers(pinned, v["vulnerable_version_range"], v["patched_versions"])]
        if flawed:
            fixes = [f for v in flawed for f in numbers(v["patched_versions"]) if f > pinned]
            found.append({"id": advisory["ghsa_id"], "severity": advisory["severity"], "url": advisory["html_url"],
                          "summary": advisory["summary"], "fixed": min(fixes, default=None)})
    return found


def from_osv(source: Source, pinned: tuple[int, ...]) -> list[dict]:
    if not osv_flaws(source, number(source.flawed)):
        raise ValueError(f"OSV has no flaw for {source.name} {source.flawed}, which has some: is the name still right?")
    return osv_flaws(source, pinned)


def osv_flaws(source: Source, pinned: tuple[int, ...]) -> list[dict]:
    query = {"package": {"ecosystem": "Bitnami", "name": source.name}, "version": dotted(pinned)}
    found, page = [], None
    while True:
        request = urllib.request.Request("https://api.osv.dev/v1/query",
                                         json.dumps({**query, **({"page_token": page} if page else {})}).encode())
        with urllib.request.urlopen(request, timeout=60) as answer:
            body = json.load(answer)
        found += [flaw for vuln in body.get("vulns", []) if (flaw := osv_flaw(vuln, pinned, source.line))]
        page = body.get("next_page_token")
        if not page:
            return found


def osv_flaw(vuln: dict, pinned: tuple[int, ...], line: int) -> dict | None:
    """The flaw, when a later version of the pinned release line fixes it."""
    fixes = [number(e["fixed"]) for a in vuln["affected"] for r in a.get("ranges", []) for e in r["events"]
             if "fixed" in e]
    ahead = [f for f in fixes if f[:line] == pinned[:line] and f > pinned]
    if not ahead:
        return None
    cve = next((a for a in vuln.get("aliases", []) if a.startswith("CVE-")), vuln["id"])
    return {"id": cve, "severity": (vuln["database_specific"].get("severity") or "unknown").lower(),
            "url": f"https://osv.dev/vulnerability/{vuln['id']}", "summary": vuln.get("summary", ""),
            "fixed": min(ahead)}


def version_of(ref: str, tag: str, variable: str) -> tuple[int, ...]:
    if not variable:
        return numbers(tag)[0]
    image = json.loads(run("docker", "buildx", "imagetools", "inspect", ref, "--format", "{{json .Image}}"))
    config = image.get("linux/amd64", image)["config"]
    return number(dict(entry.split("=", 1) for entry in config["Env"])[variable])


def pins(files: list[str]) -> dict[str, list[str]]:
    """Every pinned image once (`<repo>:<tag>@<digest>`), with the files that pin it."""
    found: dict[str, list[str]] = {}
    for file in files:
        refs, stages = [], set()
        for line in Path(file).read_text().splitlines():
            named = [] if line.lstrip().startswith("#") else ["".join(m).lower() for m in IMAGE_LINE.findall(line)]
            if set(named) - stages:
                pinned = PINNED.match(line)
                if not pinned:
                    raise ValueError(f"{file}: not `FROM` or `image:` <name>:<tag>@sha256:<digest>: {line.strip()}")
                refs.append(pinned[1])
            if stage := STAGE.match(line):
                stages.add(stage[1].lower())
        if not refs:
            raise ValueError(f"{file} pins no image")
        for ref in dict.fromkeys(refs):
            found.setdefault(ref, []).append(file)
    return found


def issue(product: str, pinned: tuple[int, ...], where: list[str], flaws: list[dict]) -> tuple[str, str]:
    worst = "critical" if any(f["severity"] == "critical" for f in flaws) else "high"
    fixes = [f["fixed"] for f in flaws if f["fixed"]]
    move = f"move to {dotted(max(fixes))} or later" if len(fixes) == len(flaws) else "not all fixed yet"
    title = f"Security: {product} {dotted(pinned)}: known high or critical flaws: {len(flaws)}, worst {worst}; {move}"
    lines = ["Pinned here:", "", *where, "", "Its high and critical advisories:", ""]
    lines += [f"- {f['severity']}: [{f['id']}]({f['url']}) {f['summary']}"
              + (f" (fixed in {dotted(f['fixed'])})" if f["fixed"] else " (no fixed version yet)")
              for f in sorted(flaws, key=lambda f: (f["severity"], f["id"]))]
    return title, "\n".join(lines)


def run(*command: str) -> str:
    return subprocess.run(command, check=True, stdout=subprocess.PIPE, text=True).stdout


def gh_json(*command: str):
    return json.loads(run("gh", *command))


def wanted(files: list[str]) -> dict[str, str]:
    """The issues that should be open: title to body."""
    found: dict[tuple[Source, tuple[int, ...]], list[str]] = {}
    for ref, places in pins(files).items():
        repo, tag = ref.split("@")[0].rsplit(":", 1)
        if repo not in SOURCES:
            raise ValueError(f"{repo} has no advisory source: add it to SOURCES")
        source = SOURCES[repo]
        where = f"- `{repo}:{tag}` in {', '.join(f'`{p}`' for p in places)}"
        found.setdefault((source, version_of(ref, tag, source.variable)), []).append(where)
    out = {}
    for (source, pinned), where in found.items():
        flaws = (from_github if source.where == "github" else from_osv)(source, pinned)
        serious = [f for f in flaws if f["severity"] in SERIOUS]
        print(f"{source.product} {dotted(pinned)}: {len(serious)} high or critical, {len(flaws)} in all")
        if serious:
            title, body = issue(source.product, pinned, where, serious)
            out[title] = body
    return out


def opened() -> dict[int, tuple[str, str]]:
    """The open issues this check opened, without their MARK."""
    listed = gh_json("issue", "list", "--label", LABEL, "--author", "app/github-actions", "--state", "open",
                     "--limit", "100", "--json", "number,title,body")
    return {i["number"]: (i["title"], i["body"].replace(MARK, "").strip()) for i in listed if MARK in i["body"]}


def open_issue(title: str, body: str) -> None:
    run("gh", "label", "create", LABEL, "--force", "--color", "b60205", "--description", "A security flaw to fix")
    print("opened", run("gh", "issue", "create", "--title", title, "--body", f"{body}\n\n{MARK}",
                        "--label", LABEL).strip())


def main(files: list[str]) -> None:
    try:
        want = wanted(files)
    except Exception:
        if FAILED not in [title for title, _ in opened().values()]:
            open_issue(FAILED, f"No image was checked. The run: {os.environ['GITHUB_SERVER_URL']}/"
                               f"{os.environ['GITHUB_REPOSITORY']}/actions/runs/{os.environ['GITHUB_RUN_ID']}")
        raise
    have = opened()
    for n, (title, body) in have.items():
        if want.get(title) != body:
            run("gh", "issue", "close", str(n), "--comment", "The pinned version or its advisories changed.")
            print("closed", n)
    for title, body in want.items():
        if (title, body) not in have.values():
            open_issue(title, body)


if __name__ == "__main__":
    main(sys.argv[1:])
