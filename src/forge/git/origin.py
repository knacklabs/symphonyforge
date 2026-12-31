"""Read a git remote URL as one comparable key, shared by sibling-checkout matching and Symphony Cloud."""
from __future__ import annotations

import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

_HOSTED_GIT_HOSTS = frozenset({"github.com", "gitlab.com", "bitbucket.org"})
_HOSTED_SSH_ALT_HOSTS = {
    "ssh.github.com": ("github.com", ":443"),
    "altssh.gitlab.com": ("gitlab.com", ":443"),
    "altssh.bitbucket.org": ("bitbucket.org", ":443"),
}


def _hosted_git_key(host: str, port: str, path_part: str, *, ssh: bool = False) -> str:
    canonical = host
    if ssh and host in _HOSTED_SSH_ALT_HOSTS:
        alt_target, alt_port = _HOSTED_SSH_ALT_HOSTS[host]
        if port not in ("", alt_port):
            return ""
        canonical = alt_target
    elif host in _HOSTED_GIT_HOSTS:
        if port not in (("", ":22") if ssh else ("",)):
            return ""
    else:
        return ""
    slug = path_part.strip("/").removesuffix(".git").strip("/")
    if not slug or slug.startswith("~") or "/" not in slug:
        return ""
    return f"hosted:{canonical}/{slug.lower()}"


def _ssh_origin_key(user: str, host: str, port: str, path_part: str, *, scp: bool) -> str:
    if user.lower() == "git" and (hosted := _hosted_git_key(host, port, path_part, ssh=True)):
        return hosted
    clean = path_part.rstrip("/")
    if scp:
        if clean.startswith("/"):
            return f"ssh:{user}@{host}{port}:/{clean.lstrip('/')}"
        if clean.startswith("~/"):
            return f"ssh:{user}@{host}{port}:~/{clean[2:].lstrip('/')}"
        if clean.startswith("~"):
            return f"ssh:{host}{port}:{clean}"
        return f"ssh:{user}@{host}{port}:~/{clean}"
    if clean.startswith("/~/"):
        return f"ssh:{user}@{host}{port}:~/{clean[3:].lstrip('/')}"
    if clean.startswith("/~"):
        return f"ssh:{host}{port}:{clean[1:]}"
    return f"ssh:{user}@{host}{port}:/{clean.lstrip('/')}"


def _normalize_origin(raw: str, *, base: Path) -> str:
    url = raw.strip()
    if not url:
        return ""
    if url.lower().startswith("file://"):
        parsed = urlsplit(url)
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            return f"file://{parsed.netloc.lower()}{unquote(parsed.path).rstrip('/')}"
        local_path = unquote(parsed.path)
        if re.match(r"^/[A-Za-z]:", local_path):
            local_path = local_path[1:]
        try:
            return f"local:{Path(local_path).resolve().as_posix().rstrip('/')}"
        except OSError:
            return f"local:{local_path.rstrip('/')}"
    if "://" in url:
        parsed = urlsplit(url)
        scheme = parsed.scheme.lower()
        host = (parsed.hostname or "").lower()
        if not host:
            return ""
        port = f":{parsed.port}" if parsed.port else ""
        if scheme in ("https", "http"):
            default_port = (scheme == "https" and parsed.port == 443) or (scheme == "http" and parsed.port == 80)
            if hosted := _hosted_git_key(host, "" if default_port else port, parsed.path):
                return hosted
            return f"http:{host}{port}/{parsed.path.strip('/')}"
        if scheme == "ssh":
            return _ssh_origin_key(parsed.username or "", host, port, parsed.path, scp=False)
        if scheme == "git":
            return f"git:{host}{port}/{parsed.path.strip('/')}"
        return f"{scheme}:{host}{port}{parsed.path.rstrip('/')}"
    if match := re.match(r"^(?:(?P<user>[^/@:]+)@)?(?P<host>[^/:]+):(?P<path>.+)$", url):
        host = match.group("host").lower()
        if len(host) > 1:  # exclude Windows drive letters like C:\repo
            return _ssh_origin_key(match.group("user") or "", host, "", match.group("path"), scp=True)
    candidate = Path(url)
    if not candidate.is_absolute():
        candidate = base / candidate
    try:
        return f"local:{candidate.resolve().as_posix().rstrip('/')}"
    except OSError:
        return f"local:{candidate.as_posix().rstrip('/')}"
