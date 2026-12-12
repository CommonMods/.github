"""Prepare one checked client JAR, or deliver those exact bytes after approval."""

import hashlib
import json
import os
import re
import secrets
import sys
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zipfile import ZipFile


LOADERS = {"fabric": "Fabric", "forge": "Forge", "neoforge": "NeoForge"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def target(repository, loader, game, changelog):
    require(re.fullmatch(r"CommonMods/[a-z0-9-]+", repository), "Unexpected repository")
    require(loader in LOADERS and re.fullmatch(r"\d+(?:\.\d+){1,2}", game), "Invalid target")
    versions = json.loads(Path("versions/targets.json").read_text(encoding="utf-8"))
    runtime = versions.get(game, {}).get(loader)
    require(runtime, "Unsupported loader and game combination")
    properties = dict(line.split("=", 1) for line in Path("versions/mod.properties")
                      .read_text(encoding="utf-8").splitlines() if "=" in line)
    version = properties["modVersion"]
    require(re.fullmatch(r"\d+\.\d+\.\d+(?:-(?:alpha|beta|rc)(?:\.\d+)?)?", version),
            "Use a version like 1.2.0 or 1.2.0-beta.1")
    slug = repository.split("/")[1]
    require(properties["modId"].replace("_", "-") == slug, "Mod ID and repository do not match")
    filename = f"{slug}-{loader}-mc{game}-{version}.jar"
    channel = "alpha" if "-alpha" in version else (
        "beta" if "-" in version or "beta" in runtime else "release")
    metadata = {
        "displayName": f"{properties['modName']} {version} ({LOADERS[loader]} {game})",
        "gameVersionNames": [game, LOADERS[loader], "Client"],
        "releaseType": channel,
        "changelog": changelog,
        "changelogType": "markdown",
    }
    if loader == "fabric":
        metadata["relations"] = {"projects": [
            {"slug": "fabric-api", "type": "requiredDependency"}
        ]}
    return filename, f"v{version}", metadata


def sha(data):
    return hashlib.sha256(data).hexdigest()


def prepare(directory, loader, name, tag, metadata):
    """Offline preview. Only the expected release JAR may leave the build tree."""
    jar = Path("loaders", loader, "build", "libs", name)
    require(jar.is_file() and not jar.is_symlink(), f"Missing expected JAR {name}")
    descriptor = {"fabric": "fabric.mod.json", "forge": "META-INF/mods.toml",
                  "neoforge": "META-INF/neoforge.mods.toml"}[loader]
    with ZipFile(jar) as archive:
        entries = archive.namelist()
        require(descriptor in entries and any(item.endswith(".class") for item in entries),
                "Missing loader metadata or compiled classes")
        require(not any(item.endswith((".java", ".key", ".pem", ".env")) or
                        item.startswith((".git/", ".ai/")) for item in entries), "Unexpected JAR entry")
        require(archive.testzip() is None, "Damaged JAR")
    data = jar.read_bytes()
    digest = sha(data)
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / name).open("xb") as output:
        output.write(data)
    summary = (f"**{tag}** · {metadata['releaseType']} · {name}\n\n"
               f"SHA-256 `{digest}`\n\n{', '.join(metadata['gameVersionNames'])}")
    print(summary)
    if os.getenv("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as output:
            print(summary, file=output)
    if os.getenv("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
            print(f"sha256={digest}", file=output)
    return digest


class NoRedirects(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def request(url, method, headers, body=None):
    # Never forward either publication credential to a redirect destination.
    req = Request(url, data=body, headers=headers, method=method)
    with build_opener(NoRedirects()).open(req, timeout=60) as response:
        return json.load(response)


def github(path, method="GET", body=None):
    host = "uploads.github.com" if isinstance(body, bytes) else "api.github.com"
    headers = {"Authorization": "Bearer " + os.environ["GH_TOKEN"],
               "Accept": "application/vnd.github+json"}
    if isinstance(body, bytes):
        headers["Content-Type"] = "application/octet-stream"
    elif body is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(body).encode()
    url = f"https://{host}/repos/{os.environ['GITHUB_REPOSITORY']}/{path}"
    return request(url, method, headers, body)


def release(tag, notes):
    commit = os.environ["GITHUB_SHA"]
    try:
        item = github(f"releases/tags/{tag}")
    except HTTPError as error:
        if error.code != 404:
            raise
        try:
            ref = github(f"git/ref/tags/{tag}")
            require(ref["object"]["sha"] == commit, "Tag already belongs to another commit")
        except HTTPError as missing:
            if missing.code != 404:
                raise
        try:
            item = github("releases", "POST", {
                "name": tag, "tag_name": tag, "target_commitish": commit, "body": notes,
                "prerelease": "-" in tag, "draft": False,
            })
        except HTTPError as conflict:
            if conflict.code != 422:
                raise
            # A concurrent loader job may already have created the shared release.
            item = github(f"releases/tags/{tag}")
    require(github(f"git/ref/tags/{tag}")["object"]["sha"] == commit, "Release tag changed")
    require(item["body"].strip() == notes, "Keep the release notes consistent across targets")
    return item


def asset(release_info, name, data):
    existing = next((a for a in release_info["assets"] if a["name"] == name), None)
    if existing is None:
        existing = github(f"releases/{release_info['id']}/assets?name={name}", "POST", data)
    require(existing["state"] == "uploaded" and existing.get("digest") == "sha256:" + sha(data),
            f"Digest mismatch for {name}. Never overwrite a published file.")
    return existing


def curseforge(project, metadata, name, data):
    boundary = secrets.token_hex(24)
    body = (
        f'--{boundary}\r\nContent-Disposition: form-data; name="metadata"\r\n'
        f'Content-Type: application/json\r\n\r\n{json.dumps(metadata)}\r\n'
        f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
        'Content-Type: application/java-archive\r\n\r\n'
    ).encode() + data + f"\r\n--{boundary}--\r\n".encode()
    result = request(f"https://minecraft.curseforge.com/api/projects/{project}/upload-file", "POST", {
        "X-Api-Token": os.environ["CURSEFORGE_TOKEN"],
        "Content-Type": f"multipart/form-data; boundary={boundary}",
    }, body)
    require(isinstance(result.get("id"), int) and result["id"] > 0, "No CurseForge file ID returned")
    return result["id"]


def deliver(directory, name, tag, metadata):
    require(os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch"
            and os.getenv("GITHUB_REF") == "refs/heads/main", "Manual main-branch dispatch required")
    require(metadata["changelog"].strip(), "Release notes are required")
    require(os.getenv("CURSEFORGE_TOKEN") and os.getenv("GH_TOKEN"), "Publication credentials are missing")
    project = os.getenv("CURSEFORGE_PROJECT_ID", "")
    require(re.fullmatch(r"[1-9][0-9]*", project), "Missing CurseForge project ID")
    file = directory / name
    require(list(directory.iterdir()) == [file] and file.is_file() and not file.is_symlink(),
            "Expected one approved JAR")
    data = file.read_bytes()
    digest = sha(data)
    require(digest == os.environ["EXPECTED_SHA256"], "Artifact content changed after validation")
    rules = github("environments/release")["protection_rules"]
    require(any(rule["type"] == "required_reviewers" and rule["reviewers"] for rule in rules),
            "Configure required reviewers on the release environment")
    info = release(tag, metadata["changelog"].strip())
    asset(info, name, data)
    checksum = asset(info, name + ".sha256", f"{digest}  {name}\n".encode())

    # The checksum asset doubles as a durable receipt across retries and workflow runs.
    previous = checksum.get("label") or ""
    prefix = f"{name}.sha256 (CurseForge {project}"
    if re.fullmatch(re.escape(prefix) + r" file [1-9][0-9]*\)", previous):
        print("Both uploads were already verified.")
        return
    require(not previous, "Check the CurseForge file history and checksum label before retrying")
    path = f"releases/assets/{checksum['id']}"
    github(path, "PATCH", {"label": prefix + " pending)"})
    try:
        file_id = curseforge(project, metadata, name, data)
    except HTTPError as error:
        # An ambiguous response must never trigger a second upload automatically.
        if 400 <= error.code < 500 and error.code not in (408, 409):
            github(path, "PATCH", {"label": ""})
        raise
    print(f"CurseForge accepted file {file_id}")
    github(path, "PATCH", {"label": f"{prefix} file {file_id})"})


def main():
    require(len(sys.argv) == 3 and sys.argv[1] in ("prepare", "publish"),
            "Usage: deliver.py prepare|publish DIRECTORY")
    directory = Path(sys.argv[2])
    loader = os.environ["LOADER"]
    args = target(os.environ["GITHUB_REPOSITORY"], loader, os.environ["GAME"],
                  os.environ.get("CHANGELOG", "").strip())
    if sys.argv[1] == "prepare":
        prepare(directory, loader, *args)
    else:
        deliver(directory, *args)


if __name__ == "__main__":
    main()
