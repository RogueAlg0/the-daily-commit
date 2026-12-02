#!/usr/bin/env python3
"""Generate a vintage-newspaper "on this day" page for GitHub activity.

Two modes. Repository mode collects everything that happened on one
month-day across every year of one or more repositories' history:
commits, issues opened and closed, pull requests merged, releases
published, tags cut, and notable comments. User mode (--author)
collects one user's whole footprint on the month-day instead: their
commits, issues and PRs opened, PRs merged, issues closed, and their
own comments, across every repository they touched.

Renders the result as a self-contained HTML page styled like a vintage
newspaper, with a gossip column up front: reverts (reverts of reverts
get flagged) and the day's most-commented threads.

Usage:
    python3 generate.py owner/repo [owner/repo ...] [--date MM-DD]
        [--out FILE] [--no-comments] [--share]
    python3 generate.py --author USER [--date MM-DD] [--out FILE] [--share]
    python3 generate.py workspace/repo-slug --platform bitbucket
        [--date MM-DD] [--out FILE]
    python3 generate.py namespace/project-slug --platform gitlab
        [--date MM-DD] [--out FILE] [--gitlab-url URL]

With --share, the finished page is published to here.now as an anonymous
site and the shareable link (24-hour expiry) is printed. Anonymous
publishing needs no account and no login. The link is unlisted but anyone
with the URL can open it, so only share editions you are comfortable
making visible.

Bitbucket mode (--platform bitbucket) reads repository activity through
the Bitbucket Cloud 2.0 API instead of the GitHub API. Credentials are
discovered in order, first hit wins: --bitbucket-token (then
BITBUCKET_API_TOKEN), the git credential helper for host=bitbucket.org,
then anonymous (public repositories only). With --bitbucket-email (or
BITBUCKET_EMAIL), the token is used as an app password over HTTP Basic;
a bare token is sent as a Bearer token. Author mode is not supported
for Bitbucket: it needs the GitHub search API. Bitbucket exposes no
releases feature and no closed_on or merged_on timestamps, so releases
are skipped and issue-close and PR-merge days are approximated from
updated_on.
GitLab mode (--platform gitlab) reads repository activity through the
GitLab REST v4 API instead of the GitHub API. The project path is
namespace/project-slug (URL-encoded automatically). Credentials are
discovered in order, first hit wins: --gitlab-token (then
GITLAB_API_TOKEN), the git credential helper for the GitLab host, then
anonymous (public projects only). With --gitlab-email (or GITLAB_EMAIL),
the token is sent as the password over HTTP Basic; a bare token is sent
as a Private-Token header. --gitlab-url (or GITLAB_URL) points at a
self-hosted instance, default https://gitlab.com. Author mode is not
supported for GitLab: it needs the GitHub search API. Unlike Bitbucket,
GitLab exposes real closed_at, merged_at, and release timestamps.

The month-day defaults to today (local time). The script authenticates with
THE_DAILY_COMMIT_TOKEN or GITHUB_TOKEN when set, and otherwise reuses the
GitHub CLI credential, so anyone logged in with `gh auth login` needs no
extra setup. Without any credential, the script uses the lower
unauthenticated rate limit and can only read public repositories. All API
calls are read-only GET requests, and nothing leaves the machine the
script runs on.
"""

import argparse
import base64
import datetime as dt
import hashlib
import html
import json
import os
import random
import re
import shutil
import shlex
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request

API = "https://api.github.com"
__version__ = "0.1.2"
MAX_ISSUE_PAGES = 10
MAX_PULL_PAGES = 5
MAX_RELEASE_PAGES = 3
MAX_COMMENT_PAGES = 2
MAX_COMMIT_PAGES = 3
MAX_YEARS = 25
MAX_TAG_DATE_LOOKUPS = 25


_cached_token = None
_token_resolved = False


def resolve_token():
    """Return a GitHub token, or "" when none is available.

    Uses THE_DAILY_COMMIT_TOKEN or GITHUB_TOKEN when set, otherwise falls
    back to the GitHub CLI's stored credential, so anyone already logged
    in with `gh auth login` needs no extra setup. The result is cached for
    the run.
    """
    global _cached_token, _token_resolved
    if _token_resolved:
        return _cached_token
    token = ""
    for var in ("THE_DAILY_COMMIT_TOKEN", "GITHUB_TOKEN"):
        token = os.environ.get(var, "").strip()
        if token:
            break
    else:
        gh = shutil.which("gh")
        if gh is not None:
            try:
                proc = subprocess.run(
                    [gh, "auth", "token"],
                    capture_output=True, text=True, timeout=15)
                candidate = proc.stdout.strip()
                if proc.returncode == 0 and candidate:
                    token = candidate
            except (OSError, subprocess.TimeoutExpired):
                token = ""
    _cached_token = token
    _token_resolved = True
    return _cached_token


def _api_get_once(path, params=None):
    """Perform one authenticated-or-anonymous GET against the GitHub API."""
    url = API + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "User-Agent": "the-daily-commit-generator",
        },
    )
    token = resolve_token()
    if token:
        req.add_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _rate_limit_wait(exc, attempt):
    """Seconds to wait before retrying a rate-limited API call.

    Honors Retry-After first, then X-RateLimit-Reset, else backs off
    exponentially from 15 seconds. Capped at 120 seconds so a stuck
    limit cannot hang the build.
    """
    headers = exc.headers or {}
    retry_after = headers.get("Retry-After")
    if retry_after:
        try:
            return min(max(float(retry_after), 1), 120)
        except ValueError:
            pass
    reset = headers.get("X-RateLimit-Reset")
    if reset:
        try:
            return min(max(float(reset) - time.time() + 1, 1), 120)
        except ValueError:
            pass
    return min(15 * (2 ** attempt), 120)


def api_get(path, params=None):
    """GET against the GitHub API, retrying rate-limit answers.

    A 403/429 rate-limit answer is retried up to three times, waiting
    as the response headers direct. Other errors raise at once, and a
    limit that survives all three retries raises as before, so callers
    that handle HTTPError see the same failures they always have.
    """
    for attempt in range(4):
        try:
            return _api_get_once(path, params)
        except urllib.error.HTTPError as exc:
            if exc.code not in (403, 429):
                raise
            if attempt == 3:
                print("error: GitHub API rate limit hit. Wait for the "
                      "limit to reset, or set THE_DAILY_COMMIT_TOKEN "
                      "(or log in with gh) for higher limits.",
                      file=sys.stderr)
                raise
            wait = _rate_limit_wait(exc, attempt)
            print("GitHub API rate limit hit; retrying in %.0fs "
                  "(attempt %d of 3)" % (wait, attempt + 1),
                  file=sys.stderr)
            time.sleep(wait)


def search_get(path, params):
    """GET against the search API, paced for its stricter rate limits.

    A 403/429 rate-limit answer is retried up to three times, waiting
    as the response headers direct; the search limit is a rolling
    minute, so a short wait clears it. Other errors raise at once.
    """
    time.sleep(2 if resolve_token() else 7)
    for attempt in range(4):
        try:
            return _api_get_once(path, params)
        except urllib.error.HTTPError as exc:
            if exc.code not in (403, 429) or attempt == 3:
                if exc.code in (403, 429):
                    print("error: GitHub search rate limit hit. Wait a "
                          "minute, or set THE_DAILY_COMMIT_TOKEN (or log "
                          "in with gh) for higher limits.",
                          file=sys.stderr)
                raise
            wait = _rate_limit_wait(exc, attempt)
            print("search rate limit hit; retrying in %.0fs "
                  "(attempt %d of 3)" % (wait, attempt + 1),
                  file=sys.stderr)
            time.sleep(wait)


def search_paged(path, q):
    """First page of a search (up to 100 hits): one author's day fits."""
    data = search_get(path, {"q": q, "per_page": 100})
    return data.get("items", [])


def api_paged(path, params, max_pages, ignore_404=False):
    """Collect up to max_pages of a paginated endpoint.

    With ignore_404, a 404 becomes an empty collection. Collection
    endpoints 404 when the feature is disabled on the repository (for
    example, pull requests on a mailing-list workflow), which means
    there is simply nothing to report.
    """
    items = []
    params = dict(params or {})
    for page in range(1, max_pages + 1):
        params["page"] = page
        try:
            batch = api_get(path, params)
        except urllib.error.HTTPError as exc:
            if ignore_404 and exc.code == 404:
                return items
            raise
        if not batch:
            break
        items.extend(batch)
        if len(batch) < params.get("per_page", 30):
            break
    return items


BB_API = "https://api.bitbucket.org/2.0"


_cached_bb_auth = None
_bb_auth_resolved = False


def bitbucket_credentials_from_git():
    """(username, password) for bitbucket.org from the git credential helper.

    Runs `git credential fill` with protocol=https and
    host=bitbucket.org on stdin, with GIT_TERMINAL_PROMPT=0 so it
    fails fast instead of prompting when nothing is stored. A
    Bitbucket app password stored for git works for the REST API
    too. Returns ("", "") when git is missing, the helper errors or
    times out, or no username and password come back. Degrades
    silently: the caller falls through to the next auth method.
    Never prints credential values.
    """
    git = shutil.which("git")
    if git is None:
        return "", ""
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        proc = subprocess.run(
            [git, "credential", "fill"],
            input="protocol=https\nhost=bitbucket.org\n",
            capture_output=True, text=True, timeout=15, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return "", ""
    if proc.returncode != 0:
        return "", ""
    username, password = "", ""
    for line in proc.stdout.splitlines():
        if line.startswith("username="):
            username = line[len("username="):].strip()
        elif line.startswith("password="):
            password = line[len("password="):].strip()
    if username and password:
        return username, password
    return "", ""


def resolve_bb_auth(email="", token=""):
    """Return (email, token, method) for Bitbucket auth.

    Precedence, first hit wins:
    1. Explicit: --bitbucket-token flag, then BITBUCKET_API_TOKEN
       env. With --bitbucket-email / BITBUCKET_EMAIL, HTTP Basic is
       used; a bare token is sent as a Bearer token.
    2. The git credential helper for host=bitbucket.org: a stored
       username and app password are used over HTTP Basic.
    3. Anonymous: public repositories only.

    method is one of "explicit", "git-credential", "anonymous". The
    result is cached for the run. Nothing here prints or logs
    credential values.
    """
    global _cached_bb_auth, _bb_auth_resolved
    if _bb_auth_resolved:
        return _cached_bb_auth
    email = email or os.environ.get("BITBUCKET_EMAIL", "").strip()
    token = token or os.environ.get("BITBUCKET_API_TOKEN", "").strip()
    if token:
        _cached_bb_auth = (email, token, "explicit")
    else:
        username, password = bitbucket_credentials_from_git()
        if username and password:
            _cached_bb_auth = (username, password, "git-credential")
        else:
            _cached_bb_auth = ("", "", "anonymous")
    _bb_auth_resolved = True
    return _cached_bb_auth


def _bb_auth_error(exc, not_found=False):
    """Raise a helpful error for Bitbucket 401/403/404 responses.

    Bitbucket returns 404 (not 401) for private repositories when
    the caller lacks access, so a 404 on the repository lookup means
    "not found or not accessible". Names the auth method in use and
    the full precedence chain, with fix instructions. Mentions no
    credential values.
    """
    method = resolve_bb_auth()[2]
    used = {
        "explicit": "--bitbucket-token / BITBUCKET_API_TOKEN",
        "git-credential": "git credential helper for host=bitbucket.org",
        "anonymous": "anonymous access",
    }[method]
    if not_found:
        what = ("Bitbucket returned 404: the repository was not found, "
                "or it is private and not accessible")
    else:
        what = "Bitbucket rejected the request (HTTP %d)" % exc.code
    raise RuntimeError(
        "error: %s with %s. "
        "Auth methods, first hit wins: --bitbucket-token / "
        "BITBUCKET_API_TOKEN, git credential helper for "
        "host=bitbucket.org, anonymous access. Fix: create a Bitbucket "
        "app password (or API token) with repository read access and "
        "pass it via --bitbucket-token, set BITBUCKET_API_TOKEN, or "
        "store it with git credential for host=bitbucket.org."
        % (what, used))


def bb_get(path, params=None):
    """Perform one GET against the Bitbucket Cloud 2.0 API.

    Auth follows resolve_bb_auth: explicit token (HTTP Basic with the
    email as the username when one is set, else a Bearer token), then
    the git credential helper over HTTP Basic, then anonymous, which
    only reads public repositories. A 401/403 raises a RuntimeError
    naming the auth methods tried and how to fix it. A 429 rate-limit
    answer is retried up to three times, waiting as the response
    headers direct; other errors raise at once. All calls are
    read-only GET requests.
    """
    url = BB_API + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "the-daily-commit-generator",
        },
    )
    email, token, method = resolve_bb_auth()
    if token:
        if method == "explicit" and not email:
            req.add_header("Authorization", "Bearer " + token)
        else:
            pair = base64.b64encode(
                ("%s:%s" % (email, token)).encode("utf-8")).decode("ascii")
            req.add_header("Authorization", "Basic " + pair)
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                _bb_auth_error(exc)
            if exc.code != 429 or attempt == 3:
                raise
            wait = _rate_limit_wait(exc, attempt)
            print("Bitbucket API rate limit hit; retrying in %.0fs "
                  "(attempt %d of 3)" % (wait, attempt + 1),
                  file=sys.stderr)
            time.sleep(wait)


def bb_paged(path, params, max_pages, ignore_404=False):
    """Collect up to max_pages from a Bitbucket paginated endpoint.

    Bitbucket paginates with ?page=N&pagelen=100 and returns
    {"values": [...], "next": ...}. Paging stops when a page returns
    fewer values than requested or no "next" link is present. With
    ignore_404, a 404 becomes an empty collection.
    """
    items = []
    params = dict(params or {})
    params["pagelen"] = params.get("pagelen", 100)
    for page in range(1, max_pages + 1):
        params["page"] = page
        try:
            data = bb_get(path, params)
        except urllib.error.HTTPError as exc:
            if ignore_404 and exc.code == 404:
                return items
            raise
        batch = data.get("values", []) if isinstance(data, dict) else []
        if not batch:
            break
        items.extend(batch)
        if len(batch) < params["pagelen"] or not data.get("next"):
            break
    return items


def bb_stamp(stamp):
    """Normalize a Bitbucket ISO 8601 stamp to a UTC "Z" stamp.

    Bitbucket returns numeric offsets (2026-10-09T12:34:56+00:00).
    month_day() and year_of() slice fixed positions, so converting to
    UTC first keeps day boundaries consistent. Returns "" for blank
    input and the input unchanged when it does not parse.
    """
    if not stamp:
        return ""
    try:
        parsed = dt.datetime.fromisoformat(stamp)
    except ValueError:
        return stamp
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def month_day(iso_stamp):
    """Extract MM-DD from an ISO 8601 timestamp. Returns None when absent."""
    if not iso_stamp or len(iso_stamp) < 10:
        return None
    return iso_stamp[5:10]


def year_of(iso_stamp):
    return int(iso_stamp[0:4])


def _straddles_new_year(mds):
    """True when the month-days span December and January."""
    months = {md[:2] for md in mds if len(md) >= 2}
    return "12" in months and "01" in months


def year_ranges(year, mds):
    """(since, until) ISO ranges covering the month-days within one year.

    A week can straddle New Year; then it becomes two ranges.
    """
    jan = sorted(md for md in mds if md.startswith("01-"))
    dec = sorted(md for md in mds if md.startswith("12-"))
    if jan and dec:
        return [("%d-%sT00:00:00Z" % (year, jan[0]),
                 "%d-%sT23:59:59.999Z" % (year, jan[-1])),
                ("%d-%sT00:00:00Z" % (year, dec[0]),
                 "%d-%sT23:59:59.999Z" % (year, dec[-1]))]
    lo, hi = min(mds), max(mds)
    return [("%d-%sT00:00:00Z" % (year, lo),
             "%d-%sT23:59:59.999Z" % (year, hi))]


def search_ranges(year, mds):
    """GitHub search date ranges covering the month-days within one year."""
    jan = sorted(md for md in mds if md.startswith("01-"))
    dec = sorted(md for md in mds if md.startswith("12-"))
    if jan and dec:
        return ["%d-%s..%d-%s" % (year, jan[0], year, jan[-1]),
                "%d-%s..%d-%s" % (year, dec[0], year, dec[-1])]
    lo, hi = min(mds), max(mds)
    return ["%d-%s..%d-%s" % (year, lo, year, hi)]


def esc(text):
    return html.escape(text or "", quote=True)


def _title_link(title):
    """Repo title as a hyperlink, when it looks like owner/repo."""
    if "/" in title and " " not in title:
        url = "https://github.com/" + title
        return '<a href="%s">%s</a>' % (esc(url), esc(title))
    return esc(title)


def _bb_title_link(title):
    """Repo title as a hyperlink to bitbucket.org, when it looks like
    workspace/repo-slug."""
    if "/" in title and " " not in title:
        workspace, slug = title.split("/", 1)
        url = BitbucketPlatform().repo_url(workspace, slug)
        return '<a href="%s">%s</a>' % (esc(url), esc(title))
    return esc(title)


def _gl_title_link(title, web_base="https://gitlab.com"):
    """Repo title as a hyperlink to the GitLab instance, when it looks
    like namespace/project-slug."""
    if "/" in title and " " not in title:
        namespace, slug = title.split("/", 1)
        url = "%s/%s/%s" % (web_base.rstrip("/"), namespace, slug)
        return '<a href="%s">%s</a>' % (esc(url), esc(title))
    return esc(title)


def profile_url(login):
    """GitHub profile URL for a login, or "" when not linkable."""
    if login and login != "unknown" and re.match(r"^[A-Za-z0-9-]+$", login):
        return "https://github.com/" + login
    return ""


class Platform:
    """A git hosting platform: URL patterns for web links.

    Subclasses define the web URL shapes for commits, pull requests,
    issues, releases, and user profiles. The API client for data
    fetching is separate (see GitHubAPI below).
    """
    name = "unknown"
    web_base = ""

    def repo_url(self, owner, repo):
        return "%s/%s/%s" % (self.web_base, owner, repo)

    def commit_url(self, owner, repo, sha):
        raise NotImplementedError

    def pr_url(self, owner, repo, number):
        raise NotImplementedError

    def issue_url(self, owner, repo, number):
        raise NotImplementedError

    def profile_url(self, login):
        if login and login != "unknown":
            return "%s/%s" % (self.web_base, login)
        return ""


class GitHubPlatform(Platform):
    name = "github"
    web_base = "https://github.com"

    def commit_url(self, owner, repo, sha):
        return "%s/%s/%s/commit/%s" % (self.web_base, owner, repo, sha)

    def pr_url(self, owner, repo, number):
        return "%s/%s/%s/pull/%s" % (self.web_base, owner, repo, number)

    def issue_url(self, owner, repo, number):
        return "%s/%s/%s/issues/%s" % (self.web_base, owner, repo, number)


class GitLabPlatform(Platform):
    name = "gitlab"
    web_base = "https://gitlab.com"

    def commit_url(self, owner, repo, sha):
        return "%s/%s/%s/-/commit/%s" % (self.web_base, owner, repo, sha)

    def pr_url(self, owner, repo, number):
        return "%s/%s/%s/-/merge_requests/%s" % (
            self.web_base, owner, repo, number)

    def issue_url(self, owner, repo, number):
        return "%s/%s/%s/-/issues/%s" % (self.web_base, owner, repo, number)


class BitbucketPlatform(Platform):
    name = "bitbucket"
    web_base = "https://bitbucket.org"

    def commit_url(self, owner, repo, sha):
        return "%s/%s/%s/commits/%s" % (self.web_base, owner, repo, sha)

    def pr_url(self, owner, repo, number):
        return "%s/%s/%s/pull-requests/%s" % (
            self.web_base, owner, repo, number)

    def issue_url(self, owner, repo, number):
        return "%s/%s/%s/issues/%s" % (self.web_base, owner, repo, number)


class GiteaPlatform(Platform):
    """Gitea and Forgejo: GitHub-compatible URL shapes."""
    name = "gitea"
    web_base = ""

    def __init__(self, base_url=""):
        self.web_base = base_url.rstrip("/")

    def commit_url(self, owner, repo, sha):
        return "%s/%s/%s/commit/%s" % (self.web_base, owner, repo, sha)

    def pr_url(self, owner, repo, number):
        return "%s/%s/%s/pulls/%s" % (self.web_base, owner, repo, number)

    def issue_url(self, owner, repo, number):
        return "%s/%s/%s/issues/%s" % (self.web_base, owner, repo, number)


class GenericGitPlatform(Platform):
    """Fallback for any git host: uses GitHub-style URLs.

    Most git forges (Gitea, Forgejo, SourceHut, etc.) copy GitHub's
    URL shapes. When the platform is unknown, this is the best guess.
    Override with --platform if the host uses different patterns.
    """
    name = "generic"

    def __init__(self, base_url=""):
        self.web_base = base_url.rstrip("/")

    def commit_url(self, owner, repo, sha):
        return "%s/%s/%s/commit/%s" % (self.web_base, owner, repo, sha)

    def pr_url(self, owner, repo, number):
        return "%s/%s/%s/pull/%s" % (self.web_base, owner, repo, number)

    def issue_url(self, owner, repo, number):
        return "%s/%s/%s/issues/%s" % (self.web_base, owner, repo, number)


PLATFORMS = {
    "github.com": GitHubPlatform(),
    "gitlab.com": GitLabPlatform(),
    "bitbucket.org": BitbucketPlatform(),
}

# Hosts that run Gitea/Forgejo (GitHub-compatible). Add more as found.
GITEA_HOSTS = {"gitea.com", "codeberg.org"}


def detect_platform(repo_ref, platform_hint=""):
    """Detect the platform from a repo reference.

    Accepts "owner/repo" (assumes GitHub), a full HTTPS URL, or an
    SSH-style "git@host:owner/repo.git". Returns (platform, owner, repo).

    The platform_hint ("github", "gitlab", "bitbucket", "gitea",
    "generic") overrides auto-detection for self-hosted or unusual
    forges. Unknown hosts fall back to GenericGitPlatform with
    GitHub-style URLs.
    """
    if platform_hint:
        hint = platform_hint.lower()
        if hint == "github":
            plat = GitHubPlatform()
        elif hint == "gitlab":
            plat = GitLabPlatform()
        elif hint == "bitbucket":
            plat = BitbucketPlatform()
        elif hint in ("gitea", "forgejo"):
            plat = GiteaPlatform()
        else:
            plat = GenericGitPlatform()
        # Re-parse just to get owner/repo/host.
        _, owner, repo, host = _parse_repo_ref(repo_ref)
        if hasattr(plat, "web_base") and not plat.web_base and host:
            plat.web_base = "https://" + host
        return plat, owner, repo

    platform, owner, repo, host = _parse_repo_ref(repo_ref)
    return platform, owner, repo


def _parse_repo_ref(repo_ref):
    """Parse a repo ref into (platform, owner, repo, host)."""
    # SSH style: git@github.com:owner/repo.git
    m = re.match(r"git@([^:]+):([^/]+)/(.+?)(?:\.git)?$", repo_ref)
    if m:
        host, owner, repo = m.groups()
        return _platform_for_host(host), owner, repo, host
    # HTTPS URL: https://github.com/owner/repo
    m = re.match(r"https?://([^/]+)/([^/]+)/(.+?)(?:\.git)?$", repo_ref)
    if m:
        host, owner, repo = m.groups()
        return _platform_for_host(host), owner, repo, host
    # Bare owner/repo: assume GitHub (backwards compatible).
    if "/" in repo_ref:
        owner, repo = repo_ref.split("/", 1)
        return GitHubPlatform(), owner, repo, "github.com"
    raise ValueError("Cannot parse repo reference: %s" % repo_ref)


def _platform_for_host(host):
    """Return the Platform for a hostname, with smart fallbacks."""
    host = host.lower()
    if host in PLATFORMS:
        return PLATFORMS[host]
    if host in GITEA_HOSTS:
        return GiteaPlatform("https://" + host)
    # Self-hosted GitLab often has "gitlab" in the hostname.
    if "gitlab" in host:
        plat = GitLabPlatform()
        plat.web_base = "https://" + host
        return plat
    # Unknown host: generic GitHub-style URLs. Works for most forges.
    return GenericGitPlatform("https://" + host)


class APIClient:
    """Abstract data source for one platform.

    Each platform implements these to fetch the raw activity data.
    The newspaper logic (filtering by month-day, scoring, rendering)
    stays platform-agnostic and works on the normalized item dicts.
    """

    def __init__(self, platform, token=""):
        self.platform = platform
        self.token = token

    def repo_info(self, owner, repo):
        """Basic repo metadata: created_at, private, etc."""
        raise NotImplementedError

    def commits(self, owner, repo, since, until):
        """Commits in the date range. Yields normalized dicts."""
        raise NotImplementedError

    def issues(self, owner, repo, state="all"):
        """Issues (not PRs) with created/closed dates."""
        raise NotImplementedError

    def pull_requests(self, owner, repo, state="closed"):
        """Pull/merge requests with merged dates."""
        raise NotImplementedError

    def releases(self, owner, repo):
        """Releases with published dates."""
        raise NotImplementedError

    def comments(self, owner, repo, since, until):
        """Issue/PR comments in the date range."""
        raise NotImplementedError


class GitHubAPIClient(APIClient):
    """GitHub REST API client. Wraps the existing api_get/api_paged."""

    def repo_info(self, owner, repo):
        return api_get("/repos/%s/%s" % (owner, repo))

    # commits(), issues(), etc. delegate to the existing fetch_*
    # functions, which already speak GitHub REST. GitLab and Bitbucket
    # subclasses will override with their own endpoints and pagination.


def _strip_inline_markdown(line):
    """Drop inline markdown syntax so the line reads as plain text.

    Headings, blockquotes, list and task-list markers, image syntax,
    link targets, backticks, and bold/italic markers are removed; the
    wrapped words stay. A line that is nothing but markers (a bare
    "---" or "***") comes back empty. Deterministic, so editions
    re-render byte-identically.
    """
    import re
    if not line:
        return ""
    line = re.sub(r"<!--.*?-->", "", line)            # HTML comments
    line = re.sub(r"!\[[^\]]*\]\([^)]*\)", "", line)  # images
    line = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", line)  # links keep text
    line = line.strip()
    # Leading block markers: headings, blockquotes, lists, then tasks.
    line = re.sub(r"^(?:#{1,6}\s+|>\s*|[-*+]\s+|\d{1,3}[.)]\s+)+", "", line)
    line = re.sub(r"^(?:\[[ xX]\]\s+)+", "", line)
    line = line.replace("`", "")
    line = line.replace("**", "").replace("__", "")
    line = re.sub(r"(?<!\S)\*(\S[^*]*?\S|\S)\*(?!\S)", r"\1", line)
    line = re.sub(r"(?<!\S)_(\S[^_]*?\S|\S)_(?!\S)", r"\1", line)
    line = line.strip()
    if line and not re.search(r"[A-Za-z0-9]", line):
        return ""
    return line


def first_line(text):
    line = (text or "").strip().split("\n")[0].strip()
    line = _strip_inline_markdown(line)
    return line if len(line) <= 140 else line[:137] + "..."


def fetch_commits(repo, mds, years):
    """Commits whose committer date falls on one of the month-days."""
    mds = set(mds)
    found = []
    for year in years:
        for since, until in year_ranges(year, mds):
            params = {"since": since, "until": until, "per_page": 100}
            for commit in api_paged("/repos/%s/commits" % repo, params,
                                    MAX_COMMIT_PAGES, ignore_404=True):
                info = commit.get("commit", {})
                author = (info.get("author") or {}).get("name") or "unknown"
                day = month_day((info.get("committer") or {}).get("date"))
                if day not in mds:
                    continue
                login = (commit.get("author") or {}).get("login") or ""
                found.append({
                    "year": year,
                    "day": day,
                    "headline": first_line(info.get("message")),
                    "byline": author,
                    "body": commit.get("sha", "")[:7],
                    "url": commit.get("html_url", ""),
                    "login": login,
                    "author_url": profile_url(login),
                })
    return found


def fetch_issues(repo, mds):
    """Non-PR issues opened or closed on the month-days, client-filtered.

    Fetches from both ends (oldest and newest) so large repositories do
    not lose recent issues to the page cap.
    """
    mds = set(mds)
    seen = set()
    opened, closed = [], []
    for direction in ("asc", "desc"):
        params = {"state": "all", "sort": "created",
                  "direction": direction, "per_page": 100}
        for issue in api_paged("/repos/%s/issues" % repo, params,
                               MAX_ISSUE_PAGES, ignore_404=True):
            if "pull_request" in issue:
                continue
            number = issue.get("number")
            if number in seen:
                continue
            seen.add(number)
            url = issue.get("html_url", "")
            byline = (issue.get("user") or {}).get("login") or "unknown"
            created_day = month_day(issue.get("created_at"))
            if created_day in mds:
                opened.append({
                    "year": year_of(issue["created_at"]),
                    "day": created_day,
                    "headline": "#%s %s" % (number, first_line(issue.get("title"))),
                    "byline": byline,
                    "body": first_line(issue.get("body")),
                    "url": url,
                    "comments": issue.get("comments", 0),
                    "author_url": profile_url(byline),
                })
            closed_day = month_day(issue.get("closed_at"))
            if closed_day in mds:
                closed.append({
                    "year": year_of(issue["closed_at"]),
                    "day": closed_day,
                    "headline": "#%s %s" % (number, first_line(issue.get("title"))),
                    "byline": byline,
                    "body": first_line(issue.get("body")),
                    "url": url,
                    "comments": issue.get("comments", 0),
                    "author_url": profile_url(byline),
                })
    return opened, closed


def fetch_merged_prs(repo, mds):
    """Pull requests merged on the month-days."""
    mds = set(mds)
    params = {"state": "closed", "sort": "updated", "direction": "desc",
              "per_page": 100}
    merged = []
    for pr in api_paged("/repos/%s/pulls" % repo, params, MAX_PULL_PAGES,
                          ignore_404=True):
        day = month_day(pr.get("merged_at"))
        if day not in mds:
            continue
        merged.append({
            "year": year_of(pr["merged_at"]),
            "day": day,
            "headline": "#%s %s (%s \u2192 %s)" % (
                pr.get("number"), first_line(pr.get("title")),
                ((pr.get("head") or {}).get("ref")) or "?",
                ((pr.get("base") or {}).get("ref")) or "?"),
            "byline": (pr.get("user") or {}).get("login") or "unknown",
            "body": first_line(pr.get("body")),
            "url": pr.get("html_url", ""),
        })
    return merged


def fetch_releases(repo, mds):
    """Releases published on the month-days."""
    mds = set(mds)
    released = []
    for rel in api_paged("/repos/%s/releases" % repo, {"per_page": 100},
                         MAX_RELEASE_PAGES, ignore_404=True):
        stamp = rel.get("published_at") or rel.get("created_at")
        day = month_day(stamp)
        if day not in mds:
            continue
        released.append({
            "year": year_of(stamp),
            "day": day,
            "headline": first_line(rel.get("name") or rel.get("tag_name")),
            "byline": (rel.get("author") or {}).get("login") or "unknown",
            "body": first_line(rel.get("body")),
            "url": rel.get("html_url", ""),
            "tag": rel.get("tag_name") or "",
        })
    return released


def fetch_tags(repo, mds, skip_names):
    """Tags cut on the month-days, best-effort for the most recent tags.

    The tags API carries no dates, so each tag's commit is resolved with
    one extra call, bounded by MAX_TAG_DATE_LOOKUPS. Tags that already
    have a GitHub release are skipped: the release announcement covers
    them.
    """
    mds = set(mds)
    found = []
    tags = api_paged("/repos/%s/tags" % repo, {"per_page": 100}, 1,
                     ignore_404=True)
    for tag in tags[:MAX_TAG_DATE_LOOKUPS]:
        name = tag.get("name") or ""
        sha = ((tag.get("commit") or {}).get("sha")) or ""
        if not name or not sha or name in skip_names:
            continue
        try:
            commit = api_get("/repos/%s/commits/%s" % (repo, sha))
        except urllib.error.HTTPError:
            continue
        info = commit.get("commit", {})
        stamp = ((info.get("committer") or {}).get("date")
                 or (info.get("author") or {}).get("date"))
        day = month_day(stamp)
        if day not in mds:
            continue
        author = ((info.get("author") or {}).get("name")
                  or (info.get("committer") or {}).get("name")
                  or "unknown")
        found.append({
            "year": year_of(stamp),
            "day": day,
            "headline": name,
            "byline": author,
            "body": first_line(info.get("message")),
            "url": "https://github.com/%s/tree/%s" % (repo, name),
        })
    return found


def fetch_comments(repo, mds):
    """Up to five issue comments written on the month-days."""
    mds = set(mds)
    params = {"sort": "created", "direction": "desc", "per_page": 100}
    picked = []
    for comment in api_paged("/repos/%s/issues/comments" % repo, params,
                             MAX_COMMENT_PAGES, ignore_404=True):
        day = month_day(comment.get("created_at"))
        if day not in mds:
            continue
        picked.append({
            "year": year_of(comment["created_at"]),
            "day": day,
            "headline": "A voice from the threads",
            "byline": (comment.get("user") or {}).get("login") or "unknown",
            "body": first_line(comment.get("body")),
            "url": comment.get("html_url", ""),
        })
        if len(picked) >= 5:
            break
    return picked


def git_run(path, *args):
    """Run git in path, return stdout. Raises RuntimeError on failure."""
    proc = subprocess.run(["git", "-C", path] + list(args),
                          capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError("git %s failed in %s: %s"
                           % (" ".join(args), path,
                              proc.stderr.strip().split("\n")[0]))
    return proc.stdout


def fetch_local_commits(path, mds):
    """Commits in the local git history on the month-days. Offline.

    Mirrors fetch_commits item for item, minus the forge links: no URL,
    no login, no profile link.
    """
    mds = set(mds)
    fmt = "%x1f".join(["%H", "%cI", "%an", "%s"])
    found = []
    for line in git_run(path, "log", "--all", "--format=" + fmt).splitlines():
        parts = line.split("\x1f")
        if len(parts) != 4:
            continue
        sha, stamp, author, subject = parts
        day = month_day(stamp)
        if day not in mds:
            continue
        found.append({
            "year": year_of(stamp),
            "day": day,
            "headline": first_line(subject),
            "byline": author or "unknown",
            "body": sha[:7],
            "url": "",
            "login": "",
            "author_url": "",
        })
    return found


def fetch_local_tags(path, mds):
    """Local tags pointing at commits on the month-days. Offline.

    Two git calls: one to list tags with their target commits, one to
    date every target in a batch.
    """
    mds = set(mds)
    # for-each-ref --format does not interpret %x escapes, so the
    # fields are joined with a literal tab: refnames cannot contain
    # control characters.
    refs = git_run(path, "for-each-ref",
                   "--format=%(refname:short)\t%(*objectname)\t%(objectname)",
                   "refs/tags").splitlines()
    specs = []
    for line in refs:
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        name, deref, obj = parts
        sha = deref or obj
        if name and sha:
            specs.append((name, sha))
    if not specs:
        return []
    fmt = "%x1f".join(["%H", "%cI", "%an", "%s"])
    dated = {}
    for line in git_run(path, "log", "--no-walk", "--format=" + fmt,
                        *[sha for _, sha in specs]).splitlines():
        parts = line.split("\x1f")
        if len(parts) == 4:
            dated[parts[0]] = parts[1:]
    found = []
    for name, sha in specs:
        stamp, author, subject = dated.get(sha, ("", "", ""))
        day = month_day(stamp)
        if day not in mds:
            continue
        found.append({
            "year": year_of(stamp),
            "day": day,
            "headline": name,
            "byline": author or "unknown",
            "body": first_line(subject),
            "url": "",
        })
    return found


HOOK_MARKER = "the-daily-commit post-commit hook"


def hook_block(tdc_py, out_path):
    """The managed post-commit block. Regenerates, then prints the link."""
    return (
        "# BEGIN %s\n" % HOOK_MARKER +
        "# Managed by: tdc --install-hook. Remove with tdc --uninstall-hook.\n" +
        "TDC_PY=%s\n" % shlex.quote(tdc_py) +
        "TDC_OUT=%s\n" % shlex.quote(out_path) +
        "if [ -f \"$TDC_PY\" ]; then\n" +
        "  mkdir -p \"$(dirname \"$TDC_OUT\")\"\n" +
        "  if python3 \"$TDC_PY\" --local . --out \"$TDC_OUT\" >/dev/null 2>&1; then\n" +
        "    echo \"Fresh paper pressed: file://$TDC_OUT\"\n" +
        "  fi\n" +
        "fi\n" +
        "# END %s\n" % HOOK_MARKER
    )


def hook_paths(path):
    """Absolute git dir and post-commit hook path for the repo at path."""
    git_dir = git_run(path, "rev-parse", "--git-dir").strip()
    if not os.path.isabs(git_dir):
        git_dir = os.path.join(os.path.abspath(path), git_dir)
    hooks_dir = os.path.join(git_dir, "hooks")
    return hooks_dir, os.path.join(hooks_dir, "post-commit")


def install_hook(path):
    """Install the opt-in post-commit hook. Never overwrites by hand.

    When a post-commit hook already exists and is not ours, print the
    block and let the user merge it in by hand.
    """
    try:
        hooks_dir, hook_path = hook_paths(path)
    except RuntimeError as exc:
        print("Not a git repository: %s" % exc)
        return
    os.makedirs(hooks_dir, exist_ok=True)
    label = os.path.basename(os.path.abspath(path)) or "repo"
    out_path = os.path.expanduser(
        os.path.join("~", ".tdc", label, "today.html"))
    block = hook_block(os.path.abspath(__file__), out_path)
    if os.path.exists(hook_path):
        with open(hook_path, encoding="utf-8") as handle:
            existing = handle.read()
        if HOOK_MARKER not in existing:
            print("A post-commit hook already lives at %s." % hook_path)
            print("tdc will not overwrite it. Merge this block by hand:")
            print()
            print(block)
            return
        start = existing.index("# BEGIN " + HOOK_MARKER)
        end = existing.index("# END " + HOOK_MARKER) + len("# END " + HOOK_MARKER)
        tail = existing[end:].lstrip("\n")
        new = existing[:start] + block
        if tail.strip():
            new += "\n" + tail
        action = "refreshed"
    else:
        new = "#!/bin/sh\n" + block
        action = "installed"
    with open(hook_path, "w", encoding="utf-8") as handle:
        handle.write(new)
    os.chmod(hook_path, 0o755)
    print("Hook %s: %s" % (action, hook_path))
    print("Every commit now presses a fresh paper to file://%s" % out_path)


def uninstall_hook(path):
    """Remove the managed post-commit block. Leaves other hooks alone."""
    try:
        _, hook_path = hook_paths(path)
    except RuntimeError as exc:
        print("Not a git repository: %s" % exc)
        return
    if not os.path.exists(hook_path):
        print("No post-commit hook to remove.")
        return
    with open(hook_path, encoding="utf-8") as handle:
        existing = handle.read()
    if HOOK_MARKER not in existing:
        print("The hook at %s is not managed by tdc. Left alone."
              % hook_path)
        return
    start = existing.index("# BEGIN " + HOOK_MARKER)
    end = existing.index("# END " + HOOK_MARKER) + len("# END " + HOOK_MARKER)
    rest = (existing[:start] + existing[end:]).strip()
    if not rest or rest == "#!/bin/sh":
        os.remove(hook_path)
    else:
        with open(hook_path, "w", encoding="utf-8") as handle:
            handle.write(existing[:start].rstrip("\n") + "\n"
                         + existing[end:].lstrip("\n"))
    print("Hook removed from %s." % hook_path)


_repo_private_cache = {}


def repo_is_private(owner, repo):
    """True when the repository is private, cached for the run."""
    key = "%s/%s" % (owner, repo)
    if key not in _repo_private_cache:
        try:
            info = api_get("/repos/%s" % key)
            _repo_private_cache[key] = bool(info.get("private"))
        except urllib.error.HTTPError:
            _repo_private_cache[key] = False
    return _repo_private_cache[key]


def bb_repo_is_private(workspace, repo):
    """True when the Bitbucket repository is private, cached for the run.

    Shares the run cache with repo_is_private under a "bb:" prefix so
    GitHub and Bitbucket lookups never collide.
    """
    key = "bb:%s/%s" % (workspace, repo)
    if key not in _repo_private_cache:
        try:
            info = bb_get("/repositories/%s/%s" % (workspace, repo))
            _repo_private_cache[key] = bool(info.get("is_private"))
        except urllib.error.HTTPError:
            _repo_private_cache[key] = False
    return _repo_private_cache[key]


def _bb_html_url(entry):
    """The web URL Bitbucket reports for a resource, or ""."""
    return ((entry.get("links") or {}).get("html") or {}).get("href", "")


def _bb_raw_name(raw):
    """Display name from a Bitbucket "Name <email>" raw author string."""
    name = (raw or "").split("<")[0].strip()
    return name or "unknown"


def bb_fetch_commits(workspace, repo, mds, years):
    """Commits whose date falls on the month-days, via Bitbucket.

    The commits endpoint lists newest-first with no server-side date
    filter, so the client filters by month-day and year. Old commits
    are skipped, not a stop: the listing is not strictly
    date-ordered, so stopping at the first old commit would drop
    newer commits listed after it. Normalized dicts match the GitHub
    fetch_commits shape.
    """
    mds = set(mds)
    found = []
    oldest = min(years)
    path = "/repositories/%s/%s/commits" % (workspace, repo)
    for entry in bb_paged(path, {}, MAX_COMMIT_PAGES, ignore_404=True):
        stamp = bb_stamp(entry.get("date", ""))
        year = year_of(stamp) if stamp else 0
        if year and year < oldest:
            continue
        day = month_day(stamp)
        if day not in mds:
            continue
        sha = entry.get("hash", "")
        found.append({
            "year": year,
            "day": day,
            "headline": first_line(entry.get("message")),
            "byline": _bb_raw_name((entry.get("author") or {}).get("raw")),
            "body": sha[:7],
            "url": _bb_html_url(entry),
            "login": "",
            "author_url": "",
        })
    return found


def bb_fetch_issues(workspace, repo, mds):
    """Issues opened or closed on the month-days, via Bitbucket.

    Bitbucket exposes no closed_on timestamp, so the closed day is
    approximated with updated_on for issues in a terminal state
    (resolved, closed, duplicate, wontfix). Opened uses created_on.
    Normalized dicts match the GitHub fetch_issues shape, with the
    issue id stored as "number".
    """
    mds = set(mds)
    seen = set()
    opened, closed = [], []
    path = "/repositories/%s/%s/issues" % (workspace, repo)
    for issue in bb_paged(path, {"sort": "-created_on"}, MAX_ISSUE_PAGES,
                          ignore_404=True):
        number = issue.get("id")
        if number in seen:
            continue
        seen.add(number)
        title = first_line(issue.get("title"))
        body = first_line(((issue.get("content") or {}).get("raw")) or "")
        byline = ((issue.get("reporter") or {}).get("display_name")
                  or "unknown")
        url = _bb_html_url(issue)
        created_stamp = bb_stamp(issue.get("created_on", ""))
        created_day = month_day(created_stamp)
        if created_day in mds:
            opened.append({
                "year": year_of(created_stamp),
                "day": created_day,
                "headline": "#%s %s" % (number, title),
                "byline": byline,
                "body": body,
                "url": url,
                "number": number,
                "comments": issue.get("comment_count", 0),
                "author_url": "",
            })
        state = (issue.get("state") or "").lower()
        if state in ("resolved", "closed", "duplicate", "wontfix"):
            updated_stamp = bb_stamp(issue.get("updated_on", ""))
            closed_day = month_day(updated_stamp)
            if closed_day in mds:
                closed.append({
                    "year": year_of(updated_stamp),
                    "day": closed_day,
                    "headline": "#%s %s" % (number, title),
                    "byline": byline,
                    "body": body,
                    "url": url,
                    "number": number,
                    "comments": issue.get("comment_count", 0),
                    "author_url": "",
                })
    return opened, closed


def bb_fetch_merged_prs(workspace, repo, mds):
    """Pull requests merged on the month-days, via Bitbucket.

    Bitbucket exposes no merged_on timestamp, so the merge day is
    approximated with updated_on for pull requests in MERGED state.
    Normalized dicts match the GitHub fetch_merged_prs shape, with
    the pull request id stored as "number".
    """
    mds = set(mds)
    merged = []
    path = "/repositories/%s/%s/pullrequests" % (workspace, repo)
    for pr in bb_paged(path, {"state": "MERGED", "sort": "-updated_on"},
                       MAX_PULL_PAGES, ignore_404=True):
        stamp = bb_stamp(pr.get("updated_on", ""))
        day = month_day(stamp)
        if day not in mds:
            continue
        number = pr.get("id")
        src = ((pr.get("source") or {}).get("branch") or {}).get("name")
        dst = ((pr.get("destination") or {}).get("branch") or {}).get("name")
        merged.append({
            "year": year_of(stamp),
            "day": day,
            "headline": "#%s %s (%s \u2192 %s)" % (
                number, first_line(pr.get("title")), src or "?",
                dst or "?"),
            "byline": ((pr.get("author") or {}).get("display_name")
                       or "unknown"),
            "body": first_line(pr.get("description")),
            "url": _bb_html_url(pr),
            "number": number,
        })
    return merged


def bb_fetch_releases(workspace, repo, mds):
    """Bitbucket has no releases feature, so this returns [].

    The edition renders without a Releases section, the same as a
    GitHub repository with no releases.
    """
    return []


def bb_fetch_tags(workspace, repo, mds, skip_names):
    """Tags cut on the month-days, via Bitbucket.

    Unlike the GitHub tags endpoint, Bitbucket returns each tag's
    date directly on the target, so no extra commit lookups are
    needed. The skip_names contract matches fetch_tags: tags already
    covered by a release are skipped. The tag URL points at the
    tagged commit through the Bitbucket URL shapes.
    """
    mds = set(mds)
    found = []
    path = "/repositories/%s/%s/refs/tags" % (workspace, repo)
    platform = BitbucketPlatform()
    for tag in bb_paged(path, {}, 1, ignore_404=True):
        name = tag.get("name") or ""
        if not name or name in skip_names:
            continue
        target = tag.get("target") or {}
        stamp = bb_stamp(target.get("date", ""))
        day = month_day(stamp)
        if day not in mds:
            continue
        sha = target.get("hash", "")
        found.append({
            "year": year_of(stamp),
            "day": day,
            "headline": name,
            "byline": _bb_raw_name((target.get("author") or {}).get("raw")),
            "body": first_line(target.get("message")),
            "url": platform.commit_url(workspace, repo, sha or name),
        })
    return found


def bb_fetch_comments(workspace, repo, mds, prs, issues):
    """Up to five pull-request or issue comments on the month-days.

    Bitbucket has no repository-wide comments endpoint, so this is
    best-effort: comments are pulled from up to 10 of the
    already-fetched pull requests and issues, filtered by month-day,
    and capped at 5 total. Normalized dicts match the GitHub
    fetch_comments shape.
    """
    mds = set(mds)
    picked = []
    targets = ([("pullrequests", pr.get("number")) for pr in prs[:5]]
               + [("issues", issue.get("number")) for issue in issues[:5]])
    for kind, number in targets[:10]:
        if number is None or len(picked) >= 5:
            continue
        path = "/repositories/%s/%s/%s/%s/comments" % (
            workspace, repo, kind, number)
        for comment in bb_paged(path, {"sort": "-created_on"}, 1,
                                ignore_404=True):
            stamp = bb_stamp(comment.get("created_on", ""))
            day = month_day(stamp)
            if day not in mds:
                continue
            content = (comment.get("content") or {}).get("raw") or ""
            picked.append({
                "year": year_of(stamp),
                "day": day,
                "headline": "A voice from the threads",
                "byline": ((comment.get("user") or {}).get("display_name")
                           or "unknown"),
                "body": first_line(content),
                "url": _bb_html_url(comment),
            })
            if len(picked) >= 5:
                break
        if len(picked) >= 5:
            break
    return picked


GL_DEFAULT_URL = "https://gitlab.com"


_cached_gl_auth = None
_gl_auth_resolved = False
_gl_api_base = GL_DEFAULT_URL + "/api/v4"
_gl_web_base = GL_DEFAULT_URL


def gitlab_credentials_from_git(host):
    """(username, password) for the GitLab host from the git credential helper.

    Runs `git credential fill` with protocol=https and host=<host> on
    stdin, with GIT_TERMINAL_PROMPT=0 so it fails fast instead of
    prompting when nothing is stored. A GitLab personal access token
    stored for git works for the REST API too. Returns ("", "") when
    git is missing, the helper errors or times out, or no username and
    password come back. Degrades silently: the caller falls through to
    the next auth method. Never prints credential values.
    """
    git = shutil.which("git")
    if git is None:
        return "", ""
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    try:
        proc = subprocess.run(
            [git, "credential", "fill"],
            input="protocol=https\nhost=%s\n" % host,
            capture_output=True, text=True, timeout=15, env=env)
    except (OSError, subprocess.TimeoutExpired):
        return "", ""
    if proc.returncode != 0:
        return "", ""
    username, password = "", ""
    for line in proc.stdout.splitlines():
        if line.startswith("username="):
            username = line[len("username="):].strip()
        elif line.startswith("password="):
            password = line[len("password="):].strip()
    if username and password:
        return username, password
    return "", ""


def resolve_gl_auth(email="", token="", gitlab_url=""):
    """Return (email, token, method) for GitLab auth.

    Precedence, first hit wins:
    1. Explicit: --gitlab-token flag, then GITLAB_API_TOKEN env.
       With --gitlab-email / GITLAB_EMAIL, the token is sent as the
       password over HTTP Basic; a bare token is sent as a
       Private-Token header.
    2. The git credential helper for the GitLab host: a stored
       username and personal access token are used over HTTP Basic.
    3. Anonymous: public projects only.

    The instance comes from --gitlab-url / GITLAB_URL, default
    https://gitlab.com. It sets the API base and the web base used
    for commit links. method is one of "explicit", "git-credential",
    "anonymous". The result is cached for the run. Nothing here prints
    or logs credential values.
    """
    global _cached_gl_auth, _gl_auth_resolved, _gl_api_base, _gl_web_base
    if _gl_auth_resolved:
        return _cached_gl_auth
    base = (gitlab_url or os.environ.get("GITLAB_URL", "")
            or GL_DEFAULT_URL).rstrip("/")
    _gl_web_base = base
    _gl_api_base = base + "/api/v4"
    host = urllib.parse.urlparse(base).hostname or "gitlab.com"
    email = email or os.environ.get("GITLAB_EMAIL", "").strip()
    token = token or os.environ.get("GITLAB_API_TOKEN", "").strip()
    if token:
        _cached_gl_auth = (email, token, "explicit")
    else:
        username, password = gitlab_credentials_from_git(host)
        if username and password:
            _cached_gl_auth = (username, password, "git-credential")
        else:
            _cached_gl_auth = ("", "", "anonymous")
    _gl_auth_resolved = True
    return _cached_gl_auth


def _gl_auth_error(exc, not_found=False):
    """Raise a helpful error for GitLab 401/403/404 responses.

    GitLab returns 404 (not 401) for private projects when the caller
    lacks access, so a 404 on the project lookup means "not found or
    not accessible". Names the auth method in use and the full
    precedence chain, with fix instructions. Mentions no credential
    values.
    """
    method = resolve_gl_auth()[2]
    host = urllib.parse.urlparse(_gl_web_base).hostname or "gitlab.com"
    used = {
        "explicit": "--gitlab-token / GITLAB_API_TOKEN",
        "git-credential": "git credential helper for host=" + host,
        "anonymous": "anonymous access",
    }[method]
    if not_found:
        what = ("GitLab returned 404: the project was not found, "
                "or it is private and not accessible")
    else:
        what = "GitLab rejected the request (HTTP %d)" % exc.code
    raise RuntimeError(
        "error: %s with %s. "
        "Auth methods, first hit wins: --gitlab-token / "
        "GITLAB_API_TOKEN, git credential helper for "
        "host=%s, anonymous access. Fix: create a GitLab personal "
        "access token with the read_api scope and pass it via "
        "--gitlab-token, set GITLAB_API_TOKEN, or store it with git "
        "credential for host=%s."
        % (what, used, host, host))


def gl_get(path, params=None):
    """Perform one GET against the GitLab REST v4 API.

    Auth follows resolve_gl_auth: a bare explicit token travels as a
    Private-Token header, HTTP Basic when an email (or git-credential
    username) is present, then anonymous, which only reads public
    projects. A 401/403 raises a RuntimeError naming the auth methods
    tried and how to fix it. A 429 rate-limit answer is retried up to
    three times, waiting as the response headers direct; other
    errors raise at once. All calls are read-only GET requests.
    """
    url = _gl_api_base + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "the-daily-commit-generator",
        },
    )
    email, token, method = resolve_gl_auth()
    if token:
        if email:
            pair = base64.b64encode(
                ("%s:%s" % (email, token)).encode("utf-8")).decode("ascii")
            req.add_header("Authorization", "Basic " + pair)
        else:
            req.add_header("Private-Token", token)
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403):
                _gl_auth_error(exc)
            if exc.code != 429 or attempt == 3:
                raise
            wait = _rate_limit_wait(exc, attempt)
            print("GitLab API rate limit hit; retrying in %.0fs "
                  "(attempt %d of 3)" % (wait, attempt + 1),
                  file=sys.stderr)
            time.sleep(wait)


def gl_paged(path, params, max_pages, ignore_404=False):
    """Collect up to max_pages from a GitLab paginated endpoint.

    GitLab paginates with ?page=N&per_page=100. Paging stops when a
    page returns fewer items than requested. With ignore_404, a 404
    becomes an empty collection.
    """
    items = []
    params = dict(params or {})
    params["per_page"] = params.get("per_page", 100)
    for page in range(1, max_pages + 1):
        params["page"] = page
        try:
            data = gl_get(path, params)
        except urllib.error.HTTPError as exc:
            if ignore_404 and exc.code == 404:
                return items
            raise
        batch = data if isinstance(data, list) else []
        if not batch:
            break
        items.extend(batch)
        if len(batch) < params["per_page"]:
            break
    return items


def gl_stamp(stamp):
    """Normalize a GitLab ISO 8601 stamp to a UTC "Z" stamp.

    GitLab returns numeric offsets (2026-10-09T12:34:56.000+02:00).
    month_day() and year_of() slice fixed positions, so converting to
    UTC first keeps day boundaries consistent. Returns "" for blank
    input and the input unchanged when it does not parse.
    """
    if not stamp:
        return ""
    try:
        parsed = dt.datetime.fromisoformat(stamp)
    except ValueError:
        return stamp
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def gl_project_path(namespace, slug):
    """URL-encoded "namespace/project-slug" for :id path segments.

    GitLab accepts the URL-encoded full path as the project id, so
    "my-group/my-project" becomes "my-group%2Fmy-project".
    """
    return urllib.parse.quote("%s/%s" % (namespace, slug), safe="")


def gl_repo_is_private(namespace, slug):
    """True when the GitLab project is private, cached for the run.

    Shares the run cache with repo_is_private under a "gl:" prefix so
    GitHub, Bitbucket, and GitLab lookups never collide.
    """
    key = "gl:%s/%s" % (namespace, slug)
    if key not in _repo_private_cache:
        try:
            info = gl_get("/projects/%s"
                          % gl_project_path(namespace, slug))
            _repo_private_cache[key] = info.get("visibility") == "private"
        except urllib.error.HTTPError:
            _repo_private_cache[key] = False
    return _repo_private_cache[key]


def _gl_user_name(user):
    """Display name from a GitLab user object, or "unknown"."""
    user = user or {}
    return user.get("name") or user.get("username") or "unknown"


def gl_fetch_commits(namespace, slug, mds, years):
    """Commits whose date falls on the month-days, via GitLab.

    The commits endpoint lists newest-first with no server-side date
    filter, so the client filters by month-day and year. Old commits
    are skipped, not a stop: the listing is not strictly
    date-ordered, so stopping at the first old commit would drop
    newer commits listed after it. Normalized dicts match the GitHub
    fetch_commits shape.
    """
    mds = set(mds)
    found = []
    oldest = min(years)
    path = ("/projects/%s/repository/commits"
            % gl_project_path(namespace, slug))
    for entry in gl_paged(path, {}, MAX_COMMIT_PAGES, ignore_404=True):
        stamp = gl_stamp(entry.get("committed_date", ""))
        year = year_of(stamp) if stamp else 0
        if year and year < oldest:
            continue
        day = month_day(stamp)
        if day not in mds:
            continue
        sha = entry.get("id", "")
        found.append({
            "year": year,
            "day": day,
            "headline": first_line(entry.get("title")),
            "byline": entry.get("author_name") or "unknown",
            "body": sha[:7],
            "url": entry.get("web_url", ""),
            "login": "",
            "author_url": "",
        })
    return found


def gl_fetch_issues(namespace, slug, mds):
    """Issues opened or closed on the month-days, via GitLab.

    GitLab exposes real created_at and closed_at timestamps, so no
    approximation is needed. Normalized dicts match the GitHub
    fetch_issues shape, with the project-scoped iid stored as
    "number".
    """
    mds = set(mds)
    seen = set()
    opened, closed = [], []
    path = "/projects/%s/issues" % gl_project_path(namespace, slug)
    for issue in gl_paged(path, {"state": "all", "order_by": "created_at",
                                 "sort": "desc"},
                          MAX_ISSUE_PAGES, ignore_404=True):
        number = issue.get("iid")
        if number in seen:
            continue
        seen.add(number)
        title = first_line(issue.get("title"))
        body = first_line(issue.get("description"))
        byline = _gl_user_name(issue.get("author"))
        url = issue.get("web_url", "")
        created_stamp = gl_stamp(issue.get("created_at", ""))
        created_day = month_day(created_stamp)
        if created_day in mds:
            opened.append({
                "year": year_of(created_stamp),
                "day": created_day,
                "headline": "#%s %s" % (number, title),
                "byline": byline,
                "body": body,
                "url": url,
                "number": number,
                "comments": issue.get("user_notes_count", 0),
                "author_url": "",
            })
        closed_stamp = gl_stamp(issue.get("closed_at", ""))
        closed_day = month_day(closed_stamp)
        if closed_day in mds:
            closed.append({
                "year": year_of(closed_stamp),
                "day": closed_day,
                "headline": "#%s %s" % (number, title),
                "byline": byline,
                "body": body,
                "url": url,
                "number": number,
                "comments": issue.get("user_notes_count", 0),
                "author_url": "",
            })
    return opened, closed


def gl_fetch_merged_prs(namespace, slug, mds):
    """Merge requests merged on the month-days, via GitLab.

    GitLab exposes a real merged_at timestamp, so the merge day is
    exact. Normalized dicts match the GitHub fetch_merged_prs shape,
    with the project-scoped iid stored as "number".
    """
    mds = set(mds)
    merged = []
    path = "/projects/%s/merge_requests" % gl_project_path(namespace, slug)
    for mr in gl_paged(path, {"state": "merged", "order_by": "updated_at",
                              "sort": "desc"},
                       MAX_PULL_PAGES, ignore_404=True):
        stamp = gl_stamp(mr.get("merged_at", ""))
        day = month_day(stamp)
        if day not in mds:
            continue
        number = mr.get("iid")
        src = mr.get("source_branch")
        dst = mr.get("target_branch")
        merged.append({
            "year": year_of(stamp),
            "day": day,
            "headline": "#%s %s (%s \u2192 %s)" % (
                number, first_line(mr.get("title")), src or "?",
                dst or "?"),
            "byline": _gl_user_name(mr.get("author")),
            "body": first_line(mr.get("description")),
            "url": mr.get("web_url", ""),
            "number": number,
        })
    return merged


def gl_fetch_releases(namespace, slug, mds):
    """Releases published on the month-days, via GitLab.

    GitLab has a real releases API with a released_at timestamp.
    Normalized dicts match the GitHub fetch_releases shape, with
    tag_name stored as "tag" so release-skipping works for tags.
    """
    mds = set(mds)
    released = []
    path = "/projects/%s/releases" % gl_project_path(namespace, slug)
    for rel in gl_paged(path, {}, MAX_RELEASE_PAGES, ignore_404=True):
        stamp = gl_stamp(rel.get("released_at", ""))
        day = month_day(stamp)
        if day not in mds:
            continue
        tag = rel.get("tag_name") or ""
        released.append({
            "year": year_of(stamp),
            "day": day,
            "headline": first_line(rel.get("name") or tag),
            "byline": _gl_user_name(rel.get("author")),
            "body": first_line(rel.get("description")),
            "url": ((rel.get("_links") or {}).get("self")) or "",
            "tag": tag,
        })
    return released


def gl_fetch_tags(namespace, slug, mds, skip_names):
    """Tags cut on the month-days, via GitLab.

    GitLab returns each tag's commit (with date and message) inline,
    so no extra commit lookups are needed. The skip_names contract
    matches fetch_tags: tags already covered by a release are
    skipped. Commit links use the instance web base, so self-hosted
    GitLab works.
    """
    mds = set(mds)
    found = []
    path = "/projects/%s/repository/tags" % gl_project_path(namespace, slug)
    for tag in gl_paged(path, {}, 1, ignore_404=True):
        name = tag.get("name") or ""
        if not name or name in skip_names:
            continue
        commit = tag.get("commit") or {}
        stamp = gl_stamp(commit.get("created_at", ""))
        day = month_day(stamp)
        if day not in mds:
            continue
        sha = commit.get("id", "")
        found.append({
            "year": year_of(stamp),
            "day": day,
            "headline": name,
            "byline": commit.get("author_name") or "unknown",
            "body": first_line(commit.get("message")),
            "url": "%s/%s/%s/-/commit/%s" % (
                _gl_web_base, namespace, slug, sha or name),
        })
    return found


def gl_fetch_comments(namespace, slug, mds, prs, issues):
    """Up to five merge-request or issue notes on the month-days.

    GitLab has no project-wide notes endpoint, so this is
    best-effort: notes are pulled from up to 10 of the
    already-fetched merge requests and issues, filtered by
    month-day, and capped at 5 total. System notes are skipped.
    Normalized dicts match the GitHub fetch_comments shape. The notes
    API carries no stable web URL, so "url" is "".
    """
    mds = set(mds)
    picked = []
    project = gl_project_path(namespace, slug)
    targets = ([("merge_requests", pr.get("number")) for pr in prs[:5]]
               + [("issues", issue.get("number")) for issue in issues[:5]])
    for kind, number in targets[:10]:
        if number is None or len(picked) >= 5:
            continue
        path = "/projects/%s/%s/%s/notes" % (project, kind, number)
        for note in gl_paged(path, {"sort": "desc",
                                    "order_by": "created_at"},
                             1, ignore_404=True):
            if note.get("system"):
                continue
            stamp = gl_stamp(note.get("created_at", ""))
            day = month_day(stamp)
            if day not in mds:
                continue
            picked.append({
                "year": year_of(stamp),
                "day": day,
                "headline": "A voice from the threads",
                "byline": _gl_user_name(note.get("author")),
                "body": first_line(note.get("body")),
                "url": "",
            })
            if len(picked) >= 5:
                break
        if len(picked) >= 5:
            break
    return picked


def author_commits(user, mds, years):
    """Commits authored by user on the month-days, via commit search."""
    mds = set(mds)
    found = []
    for year in years:
        for span in search_ranges(year, mds):
            query = "author:%s committer-date:%s" % (user, span)
            for hit in search_paged("/search/commits", query):
                info = hit.get("commit", {})
                stamp = ((info.get("committer") or {}).get("date")
                         or (info.get("author") or {}).get("date"))
                day = month_day(stamp)
                if day not in mds:
                    continue
                repo = ((hit.get("repository") or {}).get("full_name")) or "?"
                private = bool((hit.get("repository") or {}).get("private"))
                found.append({
                    "year": year_of(stamp),
                    "day": day,
                    "headline": first_line(info.get("message")),
                    "byline": "%s · %s" % (user, repo),
                    "body": hit.get("sha", "")[:7],
                    "url": hit.get("html_url", ""),
                    "login": user,
                    "private": private,
                })
    return found


def author_issue_item(hit, stamp, user, kind, head="?", base="?"):
    """One issue/PR search hit as a newspaper item."""
    repo_url = hit.get("repository_url", "").rstrip("/")
    repo = "/".join(repo_url.split("/")[-2:]) or "?"
    if kind == "PR":
        headline = "PR #%s %s (%s \u2192 %s)" % (
            hit.get("number"), first_line(hit.get("title")), head, base)
    else:
        headline = "%s #%s %s" % (kind, hit.get("number"),
                                  first_line(hit.get("title")))
    return {
        "year": year_of(stamp),
        "number": hit.get("number"),
        "headline": headline,
        "byline": "%s · %s" % (user, repo),
        "body": first_line(hit.get("body")),
        "url": hit.get("html_url", ""),
        "comments": hit.get("comments", 0),
    }


def pr_branches(owner, repo, number):
    """(head, base) branch names for a PR, ("?", "?") on failure."""
    try:
        pr = api_get("/repos/%s/%s/pulls/%s" % (owner, repo, number))
    except urllib.error.HTTPError:
        return "?", "?"
    head = ((pr.get("head") or {}).get("ref")) or "?"
    base = ((pr.get("base") or {}).get("ref")) or "?"
    return head, base


def repo_parts(hit):
    """(owner, repo) from an issue search hit's repository_url."""
    parts = hit.get("repository_url", "").rstrip("/").split("/")[-2:]
    return parts if len(parts) == 2 else (None, None)


def author_issues(user, mds, years):
    """Issues/PRs opened, merged, and issues closed by user on the days.

    Merged pull requests need one pulls-API read each: issue search
    results carry no merge date. Releases and tags have no global
    search, so they stay repository-mode only.
    """
    mds = set(mds)
    opened, prs_opened, merged, closed = [], [], [], []
    for year in years:
        for span in search_ranges(year, mds):
            for hit in search_paged(
                    "/search/issues", "author:%s created:%s" % (user, span)):
                created_day = month_day(hit.get("created_at"))
                if created_day not in mds:
                    continue
                if "pull_request" in hit:
                    owner, repo = repo_parts(hit)
                    if owner:
                        head, base = pr_branches(owner, repo,
                                                hit.get("number"))
                    else:
                        head, base = "?", "?"
                    item = author_issue_item(hit, hit.get("created_at"),
                                             user, "PR", head, base)
                else:
                    item = author_issue_item(hit, hit.get("created_at"),
                                             user, "Issue")
                item["day"] = created_day
                (prs_opened if "pull_request" in hit
                 else opened).append(item)
            for hit in search_paged(
                    "/search/issues",
                    "author:%s updated:%s type:pr" % (user, span)):
                if month_day(hit.get("closed_at")) not in mds:
                    continue
                owner, repo = repo_parts(hit)
                if not owner:
                    continue
                try:
                    pr = api_get("/repos/%s/%s/pulls/%s"
                                 % (owner, repo, hit.get("number")))
                except urllib.error.HTTPError:
                    continue
                merged_day = month_day(pr.get("merged_at"))
                if merged_day in mds:
                    head = ((pr.get("head") or {}).get("ref")) or "?"
                    base = ((pr.get("base") or {}).get("ref")) or "?"
                    item = author_issue_item(hit, pr.get("merged_at"),
                                             user, "PR", head, base)
                    item["day"] = merged_day
                    merged.append(item)
            for hit in search_paged(
                    "/search/issues",
                    "author:%s updated:%s type:issue" % (user, span)):
                closed_day = month_day(hit.get("closed_at"))
                if closed_day in mds:
                    item = author_issue_item(hit, hit.get("closed_at"),
                                             user, "Issue")
                    item["day"] = closed_day
                    closed.append(item)
    return opened, prs_opened, merged, closed


def author_comments(user, mds, years):
    """Comments the user posted on the month-days, across all repos."""
    mds = set(mds)
    found = []
    seen = set()
    for year in years:
        for span in search_ranges(year, mds):
            for hit in search_paged(
                    "/search/issues", "commenter:%s updated:%s" % (user, span)):
                owner, repo = repo_parts(hit)
                if not owner:
                    continue
                key = (owner, repo, hit.get("number"))
                if key in seen:
                    continue
                seen.add(key)
                try:
                    comments = api_paged(
                        "/repos/%s/%s/issues/%s/comments"
                        % (owner, repo, hit.get("number")),
                        {"per_page": 100}, MAX_COMMENT_PAGES)
                except urllib.error.HTTPError:
                    continue
                kind = "PR" if "pull_request" in hit else "Issue"
                for comment in comments:
                    day = month_day(comment.get("created_at"))
                    if ((comment.get("user") or {}).get("login") != user
                            or day not in mds):
                        continue
                    found.append({
                        "year": year,
                        "day": day,
                        "headline": "On %s #%s %s" % (
                            kind, hit.get("number"),
                            first_line(hit.get("title"))),
                        "byline": "%s · %s" % (user, "%s/%s" % (owner, repo)),
                        "body": first_line(comment.get("body")),
                        "url": comment.get("html_url", ""),
                    })
    return found


def article(item, style=""):
    """Render one event as a newspaper article block.

    Style can be "lead-story" (big, spans columns), "brief" (compact
    one-liner), or "" (standard).
    """
    body = "<p>%s</p>" % esc(item["body"]) if item["body"] else ""
    if item["url"]:
        headline = '<h3><a href="%s">%s</a></h3>' % (
            esc(item["url"]), esc(item["headline"]) or "(untitled)")
    else:
        headline = "<h3>%s</h3>" % (esc(item["headline"]) or "(untitled)")
    # Link the author name when we have their GitHub profile URL.
    # The byline may be "author" or "author · repo"; link the author part.
    # Falls back to treating the byline author as a GitHub login.
    byline = item["byline"]
    author_url = item.get("author_url")
    if not author_url:
        author_url = profile_url(byline.split(" · ", 1)[0])
    if author_url:
        parts = byline.split(" · ", 1)
        parts[0] = '<a href="%s">%s</a>' % (
            esc(author_url), esc(parts[0]))
        byline_html = " · ".join([parts[0]] +
                                 [esc(p) for p in parts[1:]])
    else:
        byline_html = esc(byline)
    cls = ' class="%s"' % style if style else ""
    return (
        "<article%s>\n"
        "  %s\n"
        '  <div class="byline">By %s &middot; %s</div>\n'
        "  %s\n"
        "</article>"
    ) % (cls, headline, byline_html, esc(str(item["year"])), body)


def section(title, items, preview=5, lead=False, brief=False,
            keep_order=False):
    """Render a section showing the first few articles.

    The rest hide behind a <details> expander: pure HTML, no JavaScript,
    so it works in every sandbox the page might be served from.

    Lead=True makes the first item a big lead story spanning columns.
    Brief=True renders all items as compact one-liners.
    Keep_order=True skips the default year/headline sort, for callers
    like day_by_day() whose items are already in chronological order.
    """
    if not items:
        return ""
    if not keep_order:
        # Newest year first: the freshest news leads each section.
        items = sorted(items, key=lambda i: (-i["year"], i["headline"]))
    shown, rest = items[:preview], items[preview:]
    parts = ["<section>", "<h2>%s</h2>" % esc(title)]
    for idx, item in enumerate(shown):
        if brief:
            parts.append(article(item, style="brief"))
        elif lead and idx == 0:
            parts.append(article(item, style="lead-story"))
        else:
            parts.append(article(item))
    if rest:
        parts.append('<details class="more"><summary>Show all %d</summary>'
                     % len(items))
        style = "brief" if brief else ""
        parts.extend(article(i, style=style) for i in rest)
        parts.append("</details>")
    parts.append("</section>")
    return "\n".join(parts)


def hottest_threads(opened, closed, limit=5, minimum=5):
    """The day's most-commented issues, deduped and hottest first."""
    seen = {}
    for item in opened + closed:
        seen[item["url"]] = item
    ranked = sorted(
        (i for i in seen.values() if i.get("comments", 0) >= minimum),
        key=lambda i: i["comments"], reverse=True)
    return ranked[:limit]


def find_reverts(commits):
    """Revert commits, the closest thing git has to public drama.

    A revert of a revert is flagged: somebody re-landed what somebody
    else undid, and the argument is now in the permanent record.
    """
    drama = []
    for item in commits:
        headline = item["headline"]
        if not headline.startswith("Revert "):
            continue
        entry = dict(item)
        if headline.startswith('Revert "Revert '):
            entry["headline"] = "Revert of a revert: " + headline
        drama.append(entry)
    return drama


# Words people write when they're confessing to a mistake.
CONFESSION_TOKENS = (
    "oops", "woops", "oopsie", "my bad", "my fault", "sorry",
    "mistake", "broke", "broken", "fix my", "revert my",
)
# Words that signal a temporary hack.
HACK_TOKENS = (
    "hack", "temp", "temporary", "wip", "do not merge", "dont merge",
    "please work", "yolo", "magic",
)
# "Final" is never final.
FINAL_TOKENS = ("final", "really final", "actually final", "last fix")
# Author doesn't know why it works.
IDK_TOKENS = (
    "don't know", "dont know", "not sure", "no idea", "magic",
    "no clue", "works somehow", "don't ask",
)
# Desperation.
DESPERATE_TOKENS = (
    "please", "help", "wtf", "urgent", "asap", "emergency",
    "critical", "broken prod", "prod is down",
)
# Exhaustion.
TIRED_TOKENS = (
    "tired", "late night", "3am", "midnight", "exhausted",
    "sleep", "weekend",
)
# Blaming the tool.
BLAME_TOOL_TOKENS = (
    "stupid", "damn linter", "webpack", "npm", "gradle",
    "xcode", "android studio",
)
# Overconfidence.
OVERCONFIDENT_TOKENS = (
    "should work", "probably", "hopefully", "fingers crossed",
    "trust me",
)
# Underconfidence.
UNDERCONFIDENT_TOKENS = (
    "maybe", "might fix", "try", "attempt", "see if",
)
# Typo fixes (the humblest commits).
TYPO_TOKENS = ("typo", "spelling", "whitespace", "semicolon", "lint")
# Merge pain.
MERGE_HELL_TOKENS = (
    "merge conflict", "conflict", "resolve", "damn merge",
)
# Works on my machine.
LOCAL_TOKENS = (
    "works locally", "my machine", "can't reproduce", "cant reproduce",
)
# Food-powered.
FOOD_TOKENS = ("coffee", "pizza", "beer", "caffeine")
# Deletions (satisfying).
DELETE_TOKENS = (
    "remove dead", "delete", "cleanup", "dead code", "kill",
)
# First commits.
FIRST_TOKENS = ("initial commit", "first commit", "hello world")
# Performance.
PERF_TOKENS = ("perf", "optimize", "faster", "slow", "speed up")
# Security.
SECURITY_TOKENS = ("security", "vuln", "cve", "auth fix")


# Registry of quip types: (name, tokens).
QUIP_REGISTRY = [
    ("confession", CONFESSION_TOKENS),
    ("hack", HACK_TOKENS),
    ("final", FINAL_TOKENS),
    ("idk", IDK_TOKENS),
    ("desperate", DESPERATE_TOKENS),
    ("tired", TIRED_TOKENS),
    ("blame_tool", BLAME_TOOL_TOKENS),
    ("overconfident", OVERCONFIDENT_TOKENS),
    ("underconfident", UNDERCONFIDENT_TOKENS),
    ("typo", TYPO_TOKENS),
    ("merge_hell", MERGE_HELL_TOKENS),
    ("local", LOCAL_TOKENS),
    ("food", FOOD_TOKENS),
    ("delete", DELETE_TOKENS),
    ("first", FIRST_TOKENS),
    ("perf", PERF_TOKENS),
    ("security", SECURITY_TOKENS),
]


def find_quips(commits):
    """All quip types in one pass. Returns {quip_name: [items]}.

    Content-based only: matches words people actually wrote.
    No timestamps, no counts, no math.
    """
    results = {name: [] for name, _ in QUIP_REGISTRY}
    results["shouty"] = []
    results["question"] = []
    for item in commits:
        headline = item["headline"]
        low = headline.lower()
        for name, tokens in QUIP_REGISTRY:
            if any(t in low for t in tokens):
                results[name].append(item)
        # ALL CAPS and trailing "?" need their own checks.
        words = [w for w in headline.split() if w.isalpha()]
        if len(words) >= 3 and all(w.isupper() for w in words):
            results["shouty"].append(item)
        if headline.strip().endswith("?"):
            results["question"].append(item)
    return {k: v for k, v in results.items() if v}


def overheard_box(quips):
    """Sidebar of funny things people wrote. Not inline articles.

    A newspaper doesn't list every quip as a full story; it puts
    the best ones in a box. That's what this is.
    """
    if not quips:
        return ""
    parts = ['<div class="overheard">', "<h3>Overheard</h3>"]
    for item in quips[:6]:
        who = item.get("byline", "")
        if " · " in who:
            who = who.split(" · ", 1)[0]
        parts.append(
            '<div class="quip">"%s" <span class="who">&mdash; %s</span></div>'
            % (esc(item["headline"]), esc(who)))
    parts.append("</div>")
    return "\n".join(parts)


def new_voices_box(voices, seed=""):
    """Post-it notes for first-time contributors.

    Not a formal box. Little yellow stickies, slightly rotated,
    like someone stuck them on the newspaper. Each gets a random
    tilt and a short, varied message (seeded for consistency).
    """
    if not voices:
        return ""
    import random
    rng = random.Random(seed)
    # Short, punchy, like real Post-its. Not sentences.
    messages = [
        "hi %s!",
        "hey %s!",
        "%s is new!",
        "welcome %s",
        "say hi to %s",
        "fresh: %s",
        "%s joined!",
        "new kid: %s",
    ]
    parts = ['<div class="postit-stack">']
    for v in voices[:5]:
        login = v["byline"]
        url = v.get("author_url") or ""
        name = ('<a href="%s">%s</a>' % (esc(url), esc(login))
                if url else esc(login))
        tilt = rng.uniform(-3, 3)
        msg = rng.choice(messages) % name
        parts.append(
            '<div class="postit" style="transform: rotate(%.1fdeg)">%s</div>'
            % (tilt, msg))
    parts.append("</div>")
    return "\n".join(parts)


def scatter_charms(sections, charms, seed, keep=2):
    """Insert charm boxes at seeded random positions in the layout.

    The first `keep` sections stay fixed so the paper still opens
    the same way; charm boxes land at random positions after that,
    like filler dropped into a real newspaper. Seeded, so re-renders
    stay byte-identical.
    """
    charms = [c for c in charms if c]
    if not charms:
        return sections
    out = list(sections)
    rng = random.Random(seed + "-charm-scatter")
    for charm in charms:
        out.insert(rng.randint(keep, len(out)), charm)
    return out


def charm_box(title, items, style=""):
    """A charm section with its own personality.

    Each type gets a distinct visual style, not just a boring box.
    Style is a CSS class suffix: weather, marriage, letter, missed, classified.
    """
    if not items:
        return ""
    cls = "charm-box"
    if style:
        cls += " charm-%s" % style
    parts = ['<div class="%s">' % cls, "<h4>%s</h4>" % esc(title)]
    for item in items:
        parts.append('<div class="item">')
        if item.get("headline"):
            parts.append('<span class="headline">%s</span>' %
                         esc(item["headline"]))
        if item.get("body"):
            parts.append('<br>%s' % esc(item["body"]))
        parts.append('</div>')
    parts.append("</div>")
    return "\n".join(parts)


def quip_text(item):
    """The stable identity string of a quip item for memory hashing."""
    return item.get("headline", "")


def curate_drama(candidates_by_type, limit=5, seed="", memory=None,
                 within=6, current_key="", exclude=()):
    """A newspaper editor, not a firehose.

    Takes dict of {type_name: [items]}, picks up to `limit` total,
    spreading picks across types for variety. Seeded for consistency:
    the same edition shows the same selection. Random, but respectful.

    `exclude` holds quip texts that must not be picked (the winning
    Quote of the Day), so one edition never prints its headline joke
    twice. When `memory` (an EditionMemory) is given, quips seen in
    recent editions sort after fresh ones, so repeats fade without ever
    forcing an empty pick: if every candidate was seen, the least
    stale ones still run. `current_key` excludes the edition being
    rendered, so re-renders stay byte-identical.
    """
    import random
    rng = random.Random(seed)
    # Shuffle types, then round-robin pick one from each.
    types = list(candidates_by_type.keys())
    rng.shuffle(types)
    picked = []
    pools = {t: [item for item in items if quip_text(item) not in exclude]
             for t, items in candidates_by_type.items()}
    for t in pools:
        rng.shuffle(pools[t])
        if memory is not None:
            # Stable partition: seen quips sink to the front so the
            # pop() below takes fresh ones first. Falls back to seen
            # ones when the pool of fresh quips runs dry.
            pools[t].sort(key=lambda item: memory.seen_quip(
                quip_text(item), within=within, exclude_key=current_key),
                reverse=True)
    while len(picked) < limit:
        progressed = False
        for t in types:
            if pools[t] and len(picked) < limit:
                picked.append(pools[t].pop())
                progressed = True
        if not progressed:
            break
    return picked


def funny_branch_name(branch):
    """Extract the human part of a branch name for quoting.

    "fix/PROJ-123-please-work" -> "please-work". Skips boring names.
    """
    if not branch:
        return ""
    # Take the last segment, strip ticket keys.
    part = branch.split("/")[-1]
    part = TICKET_RE.sub("", part).strip("-_")
    # Skip if it's just a ticket key or too short to be funny.
    if len(part) < 4:
        return ""
    # Skip purely descriptive names.
    boring = ("main", "master", "develop", "feature", "fix", "hotfix",
              "release", "test")
    if part.lower() in boring:
        return ""
    return part


LAUGH_TOKENS = ("haha", "lol", "lmao", "rofl", "hehe", "ha ha")
OOPS_TOKENS = ("oops", "woops", "oopsie", "uh oh", "my bad", "my fault")
SPICY_TOKENS = ("wtf", "damn", "dammit", "urgent", "asap", "sorry",
                "please", "broken", "yolo")


def has_emoji(text):
    """True when text contains an expressive emoji.

    Leading emoji is usually conventional (gitmoji puts it first), so
    only emoji past the first word counts. That is where the
    personality lives.
    """
    words = text.split(None, 1)
    expressive = words[1] if len(words) == 2 else ""
    return any(
        0x1F300 <= code <= 0x1FAFF or 0x2600 <= code <= 0x27BF
        or 0xFE00 <= code <= 0xFE0F
        for code in map(ord, expressive))


def quote_score(text):
    """Heuristic funniness score for one commit message or comment line."""
    if not text:
        return 0
    low = text.lower()
    if low.startswith("merge ") or low.startswith("revert "):
        return 0
    score = 0
    if any(t in low for t in LAUGH_TOKENS):
        score += 3
    if any(t in low for t in OOPS_TOKENS):
        score += 3
    if any(t in low for t in SPICY_TOKENS):
        score += 2
    if has_emoji(text):
        score += 2
    score += min(text.count("!"), 3)
    score += min(text.count("?"), 2)
    if '"' in text or "\u201c" in text:
        score += 1
    if any(w.isalpha() and w.isupper() and len(w) >= 4
           for w in text.split()):
        score += 2
    if len(text) < 15:
        score -= 1
    return score


def find_quote(commits, comments, minimum=5):
    """The day's most quotable line, with its author.

    Returns None when nothing clears the bar: a forced funny quote is
    worse than no quote at all.
    """
    best = None
    best_score = 0
    for item in commits:
        scored = quote_score(item["headline"])
        if scored > best_score:
            best = {"text": item["headline"], "author": item["byline"],
                    "url": item["url"]}
            best_score = scored
    for item in comments:
        scored = quote_score(item["body"])
        if scored > best_score:
            best = {"text": item["body"], "author": item["byline"],
                    "url": item["url"]}
            best_score = scored
    return best if best_score >= minimum else None


def pullquote(quote):
    """A pull-quote box with attributed author, or "" when quoteless."""
    if not quote:
        return ""
    return (
        '<aside class="pullquote">\n'
        "  <p>%s</p>\n"
        '  <div class="who">&mdash; %s</div>\n'
        "</aside>"
    ) % (esc(quote["text"]), esc(quote["author"]))


MERGE_PR_RE = re.compile(r"^Merge pull request #(\d+) from (\S+)")
MERGE_BRANCH_RE = re.compile(r"^Merge branch '([^']+)'( into (\S+))?")
TICKET_RE = re.compile(r"\b[A-Z]{2,10}-\d{1,5}\b")


def find_tickets(text):
    """Ticket keys (ABC-123) in text, deduplicated and sorted."""
    return sorted(set(TICKET_RE.findall(text or "")))


def ticket_link(key, base_url):
    """Link to the ticket in the tracker, or the bare key."""
    if base_url:
        return '<a href="%s/%s">%s</a>' % (
            esc(base_url.rstrip("/")), esc(key), esc(key))
    return esc(key)


def find_merges(commits):
    """Merge commits as drama: whose branch landed, and where.

    A merge from another author's fork is flagged cross-author; a
    direct merge into main or master gets called out. Needs the
    commit item's "login" field for the cross-author check.
    """
    found = []
    for item in commits:
        msg = item["headline"]
        note = ""
        match = MERGE_PR_RE.match(msg)
        if match:
            source = match.group(2)
            owner = None
            for sep in (":", "/"):
                if sep in source:
                    owner = source.split(sep)[0]
                    break
            merger = item.get("login", "")
            if owner and merger and owner.lower() != merger.lower():
                note = ("Cross-author merge: %s merged @%s's branch."
                        % (merger, owner))
            else:
                note = "Merged branch %s." % source
        else:
            match = MERGE_BRANCH_RE.match(msg)
            if not match:
                continue
            target = match.group(3) or ""
            if target in ("main", "master"):
                note = "Straight into %s." % target
            else:
                note = "Merged branch '%s'." % match.group(1)
        found.append({
            "year": item["year"],
            "headline": msg,
            "byline": item["byline"],
            "body": note,
            "url": item["url"],
        })
    return found


def api_new_voice_verify(item, debut_day):
    """True when the author's first repo commit is not before debut_day.

    debut_day is YYYY-MM-DD. One API call: any commit by the author
    before the debut day means they are not a new voice. Fail closed:
    anything unverifiable is not celebrated.
    """
    repo = item.get("repo", "")
    login = item.get("login", "")
    if not repo or not login or "/" not in repo:
        return False
    try:
        params = {"author": login, "until": debut_day + "T00:00:00Z",
                  "per_page": 1}
        return not api_paged("/repos/%s/commits" % repo, params, 1)
    except Exception:
        return False


def local_author_is_new(path, byline, debut_day):
    """True when byline has no local commit before debut_day (YYYY-MM-DD)."""
    if not byline or byline == "unknown":
        return False
    try:
        out = git_run(path, "log", "--all", "--format=%an%x1f%cI")
    except RuntimeError:
        return False
    for line in out.splitlines():
        name, _, stamp = line.partition("\x1f")
        if name == byline and len(stamp) >= 10 and stamp[:10] < debut_day:
            return False
    return True


def find_new_voices(commits, verify):
    """First-time contributors appearing in the paper.

    An author is new when their first-ever repo commit is in this
    paper and from the most recent year. The verify callable checks
    the full history: verify(first_item, debut_day) must be True,
    where debut_day is YYYY-MM-DD. Judging by the fetched slice
    alone misfires on young repos, where every commit ever is "from
    the most recent year".
    """
    if not commits or verify is None:
        return []
    by_author = {}
    for item in commits:
        login = item.get("login") or item.get("byline", "")
        if not login or login == "unknown":
            continue
        by_author.setdefault(login, []).append(item)
    max_year = max(i["year"] for i in commits)
    voices = []
    for login, items in list(by_author.items())[:10]:
        first = min(items, key=lambda i: (i["year"], i["day"]))
        if first["year"] != max_year:
            continue
        debut_day = "%d-%s" % (first["year"], first["day"])
        try:
            is_new = verify(first, debut_day)
        except Exception:
            is_new = False
        if not is_new:
            continue
        voices.append({
            "year": first["year"],
            "headline": "Welcome, %s!" % login,
            "byline": login,
            "body": "First appearance in the paper with: %s" %
                    first["headline"][:60],
            "url": first["url"],
            "author_url": profile_url(login),
        })
    return voices


class EditionMemory:
    """Lean cross-edition memory. Never bloats.

    Stores only hashes and counters, never full text. Bounded to
    MAX_EDITIONS entries; each entry holds at most MAX_QUIPS quip
    hashes, MAX_ADS ad hashes, and MAX_CONTRIBUTORS contributor
    hashes. record() is idempotent per edition key: re-rendering
    the same edition updates its entry in place instead of
    appending a duplicate.
    """
    MAX_EDITIONS = 10
    # Caps chosen so the file can never bloat: 5 quip hashes (curate
    # picks at most 5), 3 ad hashes (3 ads per edition), 10 contributor
    # hashes, everything else hashed to 8 chars. Worst case measured
    # at 2,494 bytes.
    MAX_QUIPS = 5
    MAX_ADS = 3
    MAX_CONTRIBUTORS = 10
    FILENAME = "editions.json"

    def __init__(self, path=None):
        import os
        if path is None:
            script_dir = os.path.dirname(os.path.abspath(__file__))
            path = os.path.join(script_dir, self.FILENAME)
        self.path = path
        self.data = {"editions": []}
        self._load()

    def _load(self):
        import json, os
        if os.path.exists(self.path):
            try:
                with open(self.path) as f:
                    self.data = json.load(f)
            except (json.JSONDecodeError, OSError, ValueError):
                self.data = {"editions": []}
        if not isinstance(self.data.get("editions"), list):
            self.data = {"editions": []}

    def _save(self):
        import json, os
        # Prune to last N before saving.
        self.data["editions"] = self.data["editions"][-self.MAX_EDITIONS:]
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.data, f, separators=(",", ":"))
        os.replace(tmp, self.path)

    def _hash(self, text):
        import hashlib
        return hashlib.md5(text.encode("utf-8")).hexdigest()[:8]

    def _recent(self, within, exclude_key=""):
        editions = self.data["editions"][-within:]
        if exclude_key:
            kh = self._hash(exclude_key)
            editions = [e for e in editions if e.get("k") != kh]
        return editions

    def record(self, key, quips=(), ads=(), contributors=(),
               lead_headline=""):
        """Record one edition. All inputs are strings; we store hashes.

        Re-rendering the same edition key updates its entry in place,
        so regeneration stays byte-identical.
        """
        edition = {
            "k": self._hash(key),
            "q": [self._hash(q) for q in quips[:self.MAX_QUIPS]],
            "a": [self._hash(a) for a in ads[:self.MAX_ADS]],
            # Hashed logins, sorted for stable output across processes.
            "c": sorted({self._hash(c) for c in contributors if c})[
                :self.MAX_CONTRIBUTORS],
            "l": self._hash(lead_headline) if lead_headline else "",
        }
        kh = edition["k"]
        self.data["editions"] = [
            e for e in self.data["editions"] if e.get("k") != kh]
        self.data["editions"].append(edition)
        self._save()

    def seen_quip(self, quip_text, within=6, exclude_key=""):
        """Has this quip appeared in the last N editions?"""
        h = self._hash(quip_text)
        for e in self._recent(within, exclude_key):
            if h in e.get("q", []):
                return True
        return False

    def seen_ad(self, ad_text, within=6, exclude_key=""):
        h = self._hash(ad_text)
        for e in self._recent(within, exclude_key):
            if h in e.get("a", []):
                return True
        return False

    def contributor_streak(self, login):
        """How many recent editions featured this contributor?"""
        lh = self._hash(login)
        count = 0
        for e in reversed(self.data["editions"]):
            if lh in e.get("c", []):
                count += 1
            else:
                break
        return count

    def size_bytes(self):
        import os
        if os.path.exists(self.path):
            return os.path.getsize(self.path)
        return 0


def repo_weather(commits, merges, issues):
    """Commit activity as a weather report.

    Pure charm: the repo's activity becomes a forecast.
    """
    n_commits = len(commits)
    n_merges = len(merges)
    n_issues = len(issues)
    if n_commits == 0:
        return "Clear skies. No activity today."
    parts = []
    if n_commits >= 20:
        parts.append("Heavy commit showers (%d)" % n_commits)
    elif n_commits >= 10:
        parts.append("Steady commits (%d)" % n_commits)
    elif n_commits >= 5:
        parts.append("Light commit drizzle (%d)" % n_commits)
    else:
        parts.append("A few commits (%d)" % n_commits)
    if n_merges > 0:
        parts.append("with a chance of merges (%d)" % n_merges)
    if n_issues > 0:
        parts.append("and scattered issues (%d)" % n_issues)
    return ", ".join(parts) + "."


def deal(rng, pool, n):
    """Deal n items from a sentence pool without replacement.

    Seeded-shuffles a copy of the pool and returns the first n items,
    reshuffling only when n exceeds the pool length (recycle, never
    error). A shuffled deck per edition keeps editions byte-identical
    across re-renders while no two items on one page share a sentence.
    """
    deck = []
    out = []
    while len(out) < n:
        if not deck:
            deck = list(pool)
            rng.shuffle(deck)
        out.append(deck.pop())
    return out


def marriage_announcements(merges, seed=""):
    """Merged branches as wedding announcements.

    Each gets a different ceremony variant, dealt without replacement
    from a seeded deck. Hotfix branches take the rushed chapel line
    first, so it can never collide with a dealt one. The parseable
    pool is filtered and shuffled before the cap, so an unparseable
    message never eats a slot.
    """
    if not merges:
        return []
    import random, re
    rng = random.Random(seed + "-marriages")
    ceremonies = [
        "In a beautiful ceremony, branch '%s' was joined in holy matrimony to main.",
        "Vows were exchanged at the registry office as '%s' wed main.",
        "In a 2am elopement, '%s' ran away with main. No one was surprised.",
        "Before the CI congregation, '%s' renewed its vows with main.",
    ]
    rushed = "In a rushed chapel ceremony between rebases, '%s' married main."
    parsed = []
    for m in merges:
        msg = m["headline"]
        match = re.search(r"from \S+/(\S+)", msg)
        if match:
            branch = match.group(1)
        else:
            match = re.search(r"Merge branch '([^']+)'", msg)
            if not match:
                continue
            branch = match.group(1)
        parsed.append((branch, m))
    # Fair selection: shuffle the parseable pool before the cap.
    pick_rng = random.Random(seed + "-marriages-pick")
    pick_rng.shuffle(parsed)
    picked = parsed[:5]
    normal = [b for b, _ in picked if "hotfix" not in b.lower()]
    dealt = iter(deal(rng, ceremonies, len(normal)))
    announcements = []
    for branch, m in picked:
        # Hotfix branches get the rushed chapel
        if "hotfix" in branch.lower():
            body = rushed % branch
        else:
            body = next(dealt) % branch
        announcements.append({
            "headline": "%s weds main" % branch,
            "byline": m["byline"],
            "body": body,
            "url": m["url"],
        })
    return announcements


def letters_to_editor(commits):
    """Commit messages that sound like complaints, as letters."""
    if not commits:
        return []
    import re
    # Messages with frustration markers
    patterns = [
        (r"\bfix\b.*\bbug\b", "Dear Editor,"),
        (r"\bhate\b", "Dear Editor,"),
        (r"\bannoying\b", "Dear Editor,"),
        (r"\bbroken\b", "Dear Editor,"),
        (r"\bwhy\b.*\?", "Dear Editor,"),
    ]
    letters = []
    for c in commits:
        msg = c["headline"].lower()
        for pattern, _ in patterns:
            if re.search(pattern, msg):
                letters.append({
                    "headline": "Letter: %s" % c["headline"][:50],
                    "byline": c["byline"],
                    "body": '"%s" - %s' % (c["headline"], c["byline"]),
                    "url": c["url"],
                })
                break
        if len(letters) >= 3:
            break
    return letters


def missed_connections(issues_opened, issues_closed, seed=""):
    """Opened-but-unclosed issues as missed connections.

    The still-open pool is filtered first, then seeded-shuffled and
    capped, so the box fills from the whole day's open issues instead
    of the first five in scan order.
    """
    import random
    # Issues that were opened but never closed (still open)
    # For simplicity: opened issues that don't appear in closed
    closed_numbers = {i.get("number") for i in issues_closed if i.get("number")}
    pool = [i for i in issues_opened if i.get("number") not in closed_numbers]
    rng = random.Random(seed + "-missed-pick")
    rng.shuffle(pool)
    missed = []
    for issue in pool[:5]:
        missed.append({
            "headline": "Missed Connection: #%s" % issue.get("number"),
            "byline": issue["byline"],
            "body": "You: %s. Me: still waiting. Let's try again?" %
                    issue["headline"][:60],
            "url": issue["url"],
        })
    return missed


def classified_ads(seed="", md=""):
    """Vintage-style fake classified ads. Weekly campaigns.

    Seeded by calendar week, not edition date: the same 3 ads run
    all week, then rotate as a block. The merge-conflict ad is an
    anchor advertiser with high rebook probability. The week comes
    from the edition month-day on a fixed reference year, so
    historical editions show their own week's campaign; without md
    it falls back to the current week. The edition seed salts the
    draw so each paper gets its own campaign.
    """
    import random, datetime
    if md:
        month, day = int(md[:2]), int(md[3:5])
        year, week, _ = datetime.date(2024, month, day).isocalendar()
    else:
        today = datetime.date.today()
        year, week, _ = today.isocalendar()
    week_seed = "%d-W%02d" % (year, week)
    rng = random.Random("%s|%s" % (week_seed, seed))
    ads = [
        "WANTED: Meaningful commit messages. No 'fix stuff'. Reward offered.",
        "FOR SALE: One slightly used merge conflict. As-is. No returns.",
        "LOST: My patience during rebase. If found, please return.",
        "HELP WANTED: Someone to review my PR. Please. Anyone.",
        "FOR TRADE: My technical debt for your clean architecture.",
        "NOTICE: The 'it works on my machine' defense is no longer valid.",
        "WANTED: A bug that reproduces consistently. Generous reward.",
        "FOR SALE: Slightly used keyboard. Keys W, A, S, D worn out.",
    ]
    # Anchor advertiser: 80% chance the merge-conflict ad runs.
    anchor = ads[1]
    pool = [a for a in ads if a != anchor]
    selected = rng.sample(pool, 2)
    if rng.random() < 0.8:
        selected.append(anchor)
    else:
        # Draw from what is left so no ad runs twice.
        selected.append(rng.choice([a for a in pool
                                   if a not in selected]))
    rng.shuffle(selected)
    items = []
    for ad in selected[:3]:
        keyword = ad.split(":", 1)[0].strip().title()
        items.append({"headline": keyword, "byline": "",
                      "body": ad, "url": ""})
    return items


def build_docket(items, ticket_url_base=""):
    """Group items by ticket key into a courtroom-style docket.

    Each ticket becomes a case with its exhibits (commits, PRs, issues).
    Witty labels mark the busiest case, cold cases, and brief appearances.
    """
    cases = {}
    for item in items:
        text = " ".join([
            item.get("headline", ""),
            item.get("body", ""),
            item.get("branch", ""),
        ])
        for key in find_tickets(text):
            cases.setdefault(key, []).append(item)
    if not cases:
        return ""
    # Busiest case first, then by key.
    ranked = sorted(cases.items(),
                    key=lambda kv: (-len(kv[1]), kv[0]))
    busiest = ranked[0][0] if ranked and len(ranked[0][1]) > 2 else None
    parts = ["<section>", "<h2>The Docket</h2>"]
    for key, exhibits in ranked:
        kinds = {}
        years = set()
        for e in exhibits:
            kinds[e.get("kind", "item")] = \
                kinds.get(e.get("kind", "item"), 0) + 1
            if e.get("year"):
                years.add(e["year"])
        bits = []
        for kind in ("commit", "PR", "issue"):
            n = kinds.get(kind, 0)
            if n:
                bits.append("%d %s%s" % (n, kind, "" if n == 1 else "s"))
        # Witty notes.
        notes = []
        if key == busiest:
            notes.append("Most argued today.")
        if years and max(years) - min(years) >= 2:
            notes.append("Reopened after %d years. The file was gathering dust."
                         % (max(years) - min(years)))
        elif len(exhibits) == 1:
            notes.append("A brief appearance before the court.")
        # Verdict from PR state.
        if any(e.get("merged") for e in exhibits):
            notes.append("Case closed.")
        elif any(e.get("kind") == "PR" for e in exhibits):
            notes.append("Adjourned.")
        headline = "Case %s &mdash; %d exhibit%s (%s)." % (
            ticket_link(key, ticket_url_base),
            len(exhibits), "" if len(exhibits) == 1 else "s",
            ", ".join(bits))
        if notes:
            headline += " " + " ".join(notes)
        parts.append("<article>\n  <h3>%s</h3>\n</article>" % headline)
    parts.append("</section>")
    return "\n".join(parts)
    """The day's most-commented issues, deduped and hottest first."""
    seen = {}
    for item in opened + closed:
        seen[item["url"]] = item
    ranked = sorted(
        (i for i in seen.values() if i.get("comments", 0) >= minimum),
        key=lambda i: i["comments"], reverse=True)
    return ranked[:limit]


def build_lede(repo, md_long, counts, years, week=False):
    when = "In the week of %s" % md_long if week else "On %s" % md_long
    total = sum(counts.values())
    span = "%d-%d" % (years[0], years[-1]) if len(years) > 1 else str(years[0])
    if total == 0:
        return ("%s, the archives of %s are quiet. Across the years %s, "
                "nothing was committed, opened, closed, merged, or released "
                "in this period." % (when, repo, span))
    bits = []
    if counts.get("commits"):
        bits.append("%d commit%s" % (counts["commits"],
                                    "" if counts["commits"] == 1 else "s"))
    if counts.get("opened"):
        bits.append("%d issue%s opened" % (counts["opened"],
                                          "" if counts["opened"] == 1 else "s"))
    if counts.get("prs_opened"):
        bits.append("%d pull request%s opened" % (
            counts["prs_opened"], "" if counts["prs_opened"] == 1 else "s"))
    if counts.get("closed"):
        bits.append("%d issue%s closed" % (counts["closed"],
                                          "" if counts["closed"] == 1
                                          else "s"))
    if counts.get("merged"):
        bits.append("%d pull request%s merged" % (
            counts["merged"], "" if counts["merged"] == 1 else "s"))
    if counts.get("merges"):
        bits.append("%d merge%s" % (counts["merges"],
                                    "" if counts["merges"] == 1 else "s"))
    if counts.get("releases"):
        bits.append("%d release%s" % (counts["releases"],
                                      "" if counts["releases"] == 1 else "s"))
    if counts.get("tags"):
        bits.append("%d tag%s cut" % (counts["tags"],
                                      "" if counts["tags"] == 1 else "s"))
    if counts.get("comments"):
        bits.append("%d notable comment%s" % (
            counts["comments"], "" if counts["comments"] == 1 else "s"))
    if counts.get("drama"):
        bits.append("%d scandal%s" % (counts["drama"],
                                      "" if counts["drama"] == 1 else "s"))
    return ("%s, across the years %s, %s saw %s."
            % (when, span, repo, "; ".join(bits)))


HERENOW_API = "https://here.now/api/v1"
HERENOW_CLIENT = "the-daily-commit"


def xkcd_link():
    """A random xkcd comic link for the footer, "" when unreachable.

    xkcd is free and serves JSON: the latest comic's number bounds the
    random pick. Two quick requests; failure never breaks the edition.
    """
    try:
        with urllib.request.urlopen("https://xkcd.com/info.0.json",
                                    timeout=10) as resp:
            latest = json.loads(resp.read().decode("utf-8"))["num"]
        num = random.randrange(1, latest + 1)
        if num == 404:
            num = 403
        with urllib.request.urlopen("https://xkcd.com/%d/info.0.json" % num,
                                    timeout=10) as resp:
            title = json.loads(resp.read().decode("utf-8")).get("title", "")
        text = "xkcd #%d: %s" % (num, title) if title else "xkcd #%d" % num
        return ' &middot; <a href="https://xkcd.com/%d/">%s</a>' % (
            num, esc(text))
    except Exception:  # noqa: BLE001 - footer treat, never fatal
        return ""


def share_html(path):
    """Publish path to here.now as an anonymous site.

    Returns the live URL (expires in 24 hours), or "" on failure.
    Anonymous publishing needs no account and no login.
    """
    try:
        with open(path, "rb") as f:
            data = f.read()
    except OSError as exc:
        print("error: cannot read %s: %s" % (path, exc), file=sys.stderr)
        return ""
    manifest = {"files": [{
        "path": "index.html",
        "size": len(data),
        "contentType": "text/html; charset=utf-8",
        "hash": hashlib.sha256(data).hexdigest(),
    }]}
    headers = {"Content-Type": "application/json",
               "x-herenow-client": HERENOW_CLIENT,
               "User-Agent": "the-daily-commit-generator"}
    try:
        create_req = urllib.request.Request(
            HERENOW_API + "/publish",
            data=json.dumps(manifest).encode(), headers=headers)
        with urllib.request.urlopen(create_req, timeout=30) as resp:
            created = json.loads(resp.read().decode("utf-8"))
        if created.get("error"):
            raise ValueError(created["error"])
        upload = created["upload"]
        for item in upload["uploads"]:
            content_type = item["headers"].get(
                "Content-Type", "text/html; charset=utf-8")
            put_req = urllib.request.Request(
                item["url"], data=data, method="PUT",
                headers={"Content-Type": content_type})
            with urllib.request.urlopen(put_req, timeout=60) as put_resp:
                if not 200 <= put_resp.status < 300:
                    raise ValueError("upload HTTP %d" % put_resp.status)
        finalize_req = urllib.request.Request(
            upload["finalizeUrl"],
            data=json.dumps({"versionId": upload["versionId"]}).encode(),
            headers=headers)
        with urllib.request.urlopen(finalize_req, timeout=30) as resp:
            finalized = json.loads(resp.read().decode("utf-8"))
        if finalized.get("error"):
            raise ValueError(finalized["error"])
        return created.get("siteUrl") or ""
    except Exception as exc:  # noqa: BLE001 - report, never crash the run
        print("error: share failed: %s" % exc, file=sys.stderr)
        return ""


def tag_repo(items, repo):
    """Stamp gathered items with their repository."""
    for item in items:
        item["repo"] = repo
    return items


def day_by_day(pairs, week_days, span):
    """Per-weekday activity summaries across the years.

    Each pair is (singular, plural, items).
    """
    items = []
    for md, label in week_days:
        bits = []
        for singular, plural, lst in pairs:
            n = sum(1 for i in lst if i.get("day") == md)
            if n:
                bits.append("%d %s" % (n, singular if n == 1 else plural))
        if not bits:
            continue
        items.append({
            "year": span,
            "headline": label,
            "byline": "The week in review",
            "body": "; ".join(bits),
            "url": "",
        })
    return section("Day by Day", items, keep_order=True)


def anniversary_batches(items, current_year, span="", seed=""):
    """Group items by anniversary: 1, 5, 10, 15, 20, 25 years ago.

    For week mode: "5 Years Ago This Week" batches.
    Only significant anniversaries get their own section.
    Each milestone pool is seed-shuffled before the 10-cap, so a busy
    anniversary reads as ten items drawn fairly from the day instead
    of the top of a fetch-order pile.
    """
    if not items:
        return ""
    import random
    # Milestone anniversaries
    milestones = {1, 5, 10, 15, 20, 25}
    by_anniversary = {}
    for item in items:
        years_ago = current_year - item.get("year", current_year)
        if years_ago in milestones:
            by_anniversary.setdefault(years_ago, []).append(item)
    if not by_anniversary:
        return ""
    parts = []
    for years_ago in sorted(by_anniversary.keys()):
        pool = list(by_anniversary[years_ago])
        random.Random(seed + "-anniv-%d" % years_ago).shuffle(pool)
        label = "%d Year%s Ago" % (years_ago, "s" if years_ago != 1 else "")
        if span == "week":
            label += " This Week"
        parts.append(section(label, pool[:10]))  # Cap at 10 per anniversary
    return "\n".join(parts)


def gather_repos(repos, mds, no_comments, week_days=(), ticket_url="",
                 memory=None, edition_key="", bitbucket=False, gitlab=False):
    """Edition data across one or more repositories.

    With bitbucket=True, repositories are workspace/repo-slug pairs
    read through the Bitbucket Cloud 2.0 API instead of the GitHub
    API. With gitlab=True, repositories are namespace/project-slug
    pairs read through the GitLab REST v4 API instead of the
    GitHub API. Everything downstream of the fetch step is
    identical.
    """
    current_year = dt.datetime.now().year
    data = {"commits": [], "opened": [], "closed": [], "merged": [],
            "releases": [], "tags": [], "comments": []}
    created = []
    private = False
    for repo in repos:
        if bitbucket:
            workspace, slug = repo.split("/", 1)
            try:
                info = bb_get("/repositories/%s/%s" % (workspace, slug))
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    _bb_auth_error(exc, not_found=True)
                raise
            created.append(year_of(bb_stamp(
                info.get("created_on", "2020-01-01T00:00:00Z"))))
            private = private or bb_repo_is_private(workspace, slug)
            years = list(range(created[-1], current_year + 1))[-MAX_YEARS:]
            data["commits"].extend(tag_repo(
                bb_fetch_commits(workspace, slug, mds, years), repo))
            opened, closed = bb_fetch_issues(workspace, slug, mds)
            data["opened"].extend(tag_repo(opened, repo))
            data["closed"].extend(tag_repo(closed, repo))
            repo_merged = tag_repo(bb_fetch_merged_prs(workspace, slug, mds),
                                   repo)
            data["merged"].extend(repo_merged)
            repo_releases = tag_repo(
                bb_fetch_releases(workspace, slug, mds), repo)
            data["releases"].extend(repo_releases)
            data["tags"].extend(tag_repo(
                bb_fetch_tags(workspace, slug, mds,
                              {r["tag"] for r in repo_releases if r["tag"]}),
                repo))
            if not no_comments:
                data["comments"].extend(tag_repo(
                    bb_fetch_comments(workspace, slug, mds,
                                      repo_merged, opened), repo))
            continue
        if gitlab:
            namespace, slug = repo.split("/", 1)
            project = gl_project_path(namespace, slug)
            try:
                info = gl_get("/projects/%s" % project)
            except urllib.error.HTTPError as exc:
                if exc.code == 404:
                    _gl_auth_error(exc, not_found=True)
                raise
            created.append(year_of(gl_stamp(
                info.get("created_at", "2020-01-01T00:00:00Z"))))
            private = private or gl_repo_is_private(namespace, slug)
            years = list(range(created[-1], current_year + 1))[-MAX_YEARS:]
            data["commits"].extend(tag_repo(
                gl_fetch_commits(namespace, slug, mds, years), repo))
            opened, closed = gl_fetch_issues(namespace, slug, mds)
            data["opened"].extend(tag_repo(opened, repo))
            data["closed"].extend(tag_repo(closed, repo))
            repo_merged = tag_repo(gl_fetch_merged_prs(namespace, slug, mds),
                                   repo)
            data["merged"].extend(repo_merged)
            repo_releases = tag_repo(
                gl_fetch_releases(namespace, slug, mds), repo)
            data["releases"].extend(repo_releases)
            data["tags"].extend(tag_repo(
                gl_fetch_tags(namespace, slug, mds,
                              {r["tag"] for r in repo_releases if r["tag"]}),
                repo))
            if not no_comments:
                data["comments"].extend(tag_repo(
                    gl_fetch_comments(namespace, slug, mds,
                                      repo_merged, opened), repo))
            continue
        info = api_get("/repos/%s" % repo)
        created.append(year_of(info.get("created_at", "2020-01-01T00:00:00Z")))
        private = private or bool(info.get("private"))
        years = list(range(created[-1], current_year + 1))[-MAX_YEARS:]
        data["commits"].extend(tag_repo(fetch_commits(repo, mds, years), repo))
        opened, closed = fetch_issues(repo, mds)
        data["opened"].extend(tag_repo(opened, repo))
        data["closed"].extend(tag_repo(closed, repo))
        data["merged"].extend(tag_repo(fetch_merged_prs(repo, mds), repo))
        repo_releases = tag_repo(fetch_releases(repo, mds), repo)
        data["releases"].extend(repo_releases)
        data["tags"].extend(tag_repo(
            fetch_tags(repo, mds,
                       {r["tag"] for r in repo_releases if r["tag"]}), repo))
        if not no_comments:
            data["comments"].extend(tag_repo(fetch_comments(repo, mds), repo))
    single = len(repos) == 1
    title = repos[0] if single else ", ".join(repos)
    label = repos[0] if single else "%d repositories" % len(repos)
    if not single:
        for item in (data["commits"] + data["opened"] + data["closed"]
                     + data["merged"] + data["releases"] + data["tags"]
                     + data["comments"]):
            item["byline"] = "%s · %s" % (item["byline"], item["repo"])
    return assemble_edition(data, title, label, created, private, mds,
                            week_days, ticket_url, memory, edition_key,
                            subject={"repos": repos},
                            new_voice_verify=api_new_voice_verify)


def derby_box(commits, by="login"):
    """The Daily Derby: a commit-count race card.

    Counts commits per runner, ranks the top five, and draws each
    a bar sized to the leader. With by="login" (the default) the
    runners are contributors; with by="repo" they are
    repositories, parsed from "user · owner/repo" bylines for
    the author paper. Needs at least two runners: a one-horse
    race is no race at all. Placement is random: it rides the
    charm scatter with the other charm boxes.
    """
    counts = {}
    urls = {}
    for item in commits:
        if by == "repo":
            bits = item.get("byline", "").split(" · ", 1)
            key = bits[1].strip() if len(bits) == 2 else ""
            url = "https://github.com/" + key if "/" in key else ""
        else:
            key = item.get("login") or item.get("byline", "")
            url = item.get("author_url") or ""
        if not key or key == "unknown":
            continue
        counts[key] = counts.get(key, 0) + 1
        if url:
            urls[key] = url
    if len(counts) < 2:
        return ""
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
    top = ranked[0][1]
    places = ("1st", "2nd", "3rd", "4th", "5th")
    parts = ['<div class="charm-box charm-derby">', "<h4>The Daily Derby</h4>"]
    for (key, n), place in zip(ranked, places):
        width = max(6, int(100 * n / top))
        name = esc(key)
        if urls.get(key):
            name = '<a href="%s">%s</a>' % (esc(urls[key]), esc(key))
        parts.append(
            '<div class="derby-row">'
            '<span class="derby-place">%s</span>'
            '<span class="derby-runner">%s</span>'
            '<span class="derby-track">'
            '<span class="derby-bar" style="width:%d%%"></span>'
            "</span>"
            '<span class="derby-count">%d commit%s</span>'
            "</div>" % (place, name, width, n, "" if n == 1 else "s"))
    parts.append("</div>")
    return "\n".join(parts)


def assemble_edition(data, title, label, created, private, mds, week_days,
                     ticket_url, memory, edition_key, record_line=None,
                     subject=None, new_voice_verify=None):
    """Shared edition assembly for API, local, and multi-repo gathers.

    Everything downstream of the fetch step: curation, charm sections,
    the docket, and the final edition dict.
    """
    current_year = dt.datetime.now().year
    years = list(range(min(created), current_year + 1))[-MAX_YEARS:]
    span = "%d-%d" % (years[0], years[-1]) if len(years) > 1 else str(years[0])
    # Seed span from the years the data actually covers, not the wall
    # clock: the old span ended at the current year, so every January
    # changed the seed and reshuffled the curation for the same data.
    seed_years = sorted({i["year"] for items in data.values()
                         for i in items if i.get("year")}) or years
    seed_span = ("%d-%d" % (seed_years[0], seed_years[-1])
                 if len(seed_years) > 1 else str(seed_years[0]))
    counts = {key: len(items) for key, items in data.items()}
    # Newspaper-style curation: many quip types, but only a few make
    # the edition. Seeded by date for consistency.
    seed = "%s-%s" % (mds[0] if mds else "", seed_span)
    candidates = find_quips(data["commits"])
    candidates["revert"] = find_reverts(data["commits"])
    quote = find_quote(data["commits"], data["comments"])
    quips = curate_drama(candidates, limit=5, seed=seed, memory=memory,
                         current_key=edition_key,
                         exclude={quote["text"]} if quote else ())
    for q in quips:
        q["quip_type"] = "quip"
    drama = (quips + hottest_threads(data["opened"], data["closed"]))
    counts["drama"] = len(drama)
    merges = find_merges(data["commits"])
    counts["merges"] = len(merges)
    # Tag items for the docket.
    for item in data["commits"]:
        item["kind"] = "commit"
    for item in data["opened"] + data["closed"]:
        item["kind"] = "issue"
    for item in data["merged"]:
        item["kind"] = "PR"
        item["merged"] = True
    docket_items = (data["commits"] + data["opened"] + data["closed"]
                    + data["merged"])
    # Separate serious drama (reverts, hot threads) from quips.
    # Quips go in the Overheard sidebar, not as full articles.
    serious = [d for d in drama if d.get("quip_type") != "quip"]
    quip_items = [d for d in drama if d.get("quip_type") == "quip"]
    voices = find_new_voices(data["commits"], new_voice_verify)
    seed = "%s-%s" % (mds[0] if mds else "", seed_span)
    # Charm sections
    weather_text = repo_weather(data["commits"], merges, data["opened"])
    marriages = marriage_announcements(merges, seed=seed)
    letters = letters_to_editor(data["commits"])
    missed = missed_connections(data["opened"], data["closed"], seed=seed)
    ads = classified_ads(seed=seed, md=mds[0] if mds else "")
    sections = [
        pullquote(quote),
        new_voices_box(voices, seed=seed),
        overheard_box(quip_items),
        section("Scandals & Corrections", serious),
        build_docket(docket_items, ticket_url),
        section("Merges", merges),
        section("Releases", data["releases"], lead=True),
        section("From the Commit Ledger", data["commits"], lead=True),
        section("Tags Cut", data["tags"], brief=True),
        section("Issues Opened", data["opened"], brief=True),
        section("Issues Closed", data["closed"], brief=True),
        section("Pull Requests Merged", data["merged"], lead=True),
        section("Voices From the Threads", data["comments"]),
    ]
    charms = [
        charm_box("Weather", [{"headline": "", "body": weather_text}],
                  style="weather"),
        charm_box("Marriages", marriages, style="marriage"),
        charm_box("Letters to the Editor", letters, style="letter"),
        charm_box("Missed Connections", missed, style="missed"),
        charm_box("Classifieds", ads, style="classified"),
        derby_box(data["commits"]),
    ]
    if week_days:
        pairs = [("commit", "commits", data["commits"]),
                 ("issue opened", "issues opened", data["opened"]),
                 ("issue closed", "issues closed", data["closed"]),
                 ("pull request merged", "pull requests merged",
                  data["merged"]),
                 ("release", "releases", data["releases"]),
                 ("tag", "tags", data["tags"]),
                 ("comment", "comments", data["comments"])]
        sections.insert(1, day_by_day(pairs, week_days, span))
        # Anniversary batches: group by milestone years ago
        import datetime
        current_year = datetime.date.today().year
        all_items = (data["commits"] + data["opened"] + data["closed"] +
                     data["merged"] + data["releases"])
        anniv = anniversary_batches(all_items, current_year, span="week",
                                    seed=seed)
        if anniv:
            sections.insert(2, anniv)
    sections = scatter_charms(sections, charms, seed)
    body = "\n".join(sections)
    if memory is not None and edition_key:
        memory.record(
            edition_key,
            quips=[quip_text(q) for q in quips],
            ads=[a.get("headline", "") for a in ads],
            contributors=[c.get("login") or c.get("byline", "")
                          for c in data["commits"]],
            lead_headline=(quote or {}).get("text", ""),
        )
    return {
        "title": title,
        "label": label,
        "years": years,
        "counts": counts,
        "body": body,
        "record": (record_line
                   or ("Compiled from the private record" if private
                       else "Compiled from the public record")),
        "subject": (subject if subject is not None
                    else {"repos": [label]}),
    }


def gather_local(path, mds, no_comments, week_days=(), ticket_url="",
                 memory=None, edition_key=""):
    """Edition data from a local git checkout. Offline, no API calls.

    Issues, pull requests, releases, and comments need a forge API,
    so the local edition covers commits and tags. Everything
    downstream of the fetch step is identical.
    """
    current_year = dt.datetime.now().year
    abspath = os.path.abspath(path)
    label = os.path.basename(abspath) or "repo"
    data = {"commits": [], "opened": [], "closed": [], "merged": [],
            "releases": [], "tags": [], "comments": []}
    commits = fetch_local_commits(path, mds)
    data["commits"].extend(tag_repo(commits, label))
    data["tags"].extend(tag_repo(fetch_local_tags(path, mds), label))
    born = [c["year"] for c in commits] + [current_year]
    return assemble_edition(
        data, label, label, [min(born)], False, mds, week_days,
        ticket_url, memory, edition_key,
        record_line="Compiled from the local record",
        subject={"repos": [label], "local": abspath},
        new_voice_verify=lambda item, day: local_author_is_new(
            abspath, item.get("byline", ""), day))


def gather_author(user, mds, week_days=(), ticket_url="", memory=None,
                  edition_key=""):
    """Edition data for one user's full activity on the month-days.

    Commits, issues and PRs opened, PRs merged, issues closed, and the
    user's own comments, across every repository they touched. Built on
    the commit and issue search APIs, so it is paced for search rate
    limits.
    """
    info = api_get("/users/%s" % user)
    created_year = year_of(info.get("created_at", "2020-01-01T00:00:00Z"))
    current_year = dt.datetime.now().year
    years = list(range(created_year, current_year + 1))[-MAX_YEARS:]
    span = "%d-%d" % (years[0], years[-1]) if len(years) > 1 else str(years[0])
    commits = author_commits(user, mds, years)
    opened, prs_opened, merged, closed = author_issues(user, mds, years)
    comments = author_comments(user, mds, years)
    # The edition draws from the private record when any included activity
    # comes from a private repository. Commit search hits carry the flag;
    # issue and comment repos are checked directly, cached per repo.
    has_private = any(i.get("private") for i in commits)
    if not has_private:
        seen_repos = set()
        for item in opened + prs_opened + merged + closed + comments:
            byline = item.get("byline", "")
            if " · " in byline:
                repo = byline.split(" · ", 1)[1].strip()
                if "/" in repo and repo not in seen_repos:
                    seen_repos.add(repo)
                    owner, name = repo.split("/", 1)
                    if repo_is_private(owner, name):
                        has_private = True
                        break
    counts = {"commits": len(commits), "opened": len(opened),
              "prs_opened": len(prs_opened), "merged": len(merged),
              "closed": len(closed), "comments": len(comments)}
    seed_years = sorted({i["year"] for i in
                         commits + opened + prs_opened + merged + closed + comments
                         if i.get("year")}) or years
    seed_span = ("%d-%d" % (seed_years[0], seed_years[-1])
                 if len(seed_years) > 1 else str(seed_years[0]))
    seed = "%s-%s" % (mds[0] if mds else "", seed_span)
    candidates = find_quips(commits)
    candidates["revert"] = find_reverts(commits)
    quote = find_quote(commits, comments)
    quips = curate_drama(candidates, limit=5, seed=seed, memory=memory,
                         current_key=edition_key,
                         exclude={quote["text"]} if quote else ())
    for q in quips:
        q["quip_type"] = "quip"
    drama = (quips + hottest_threads(opened + prs_opened, closed))
    counts["drama"] = len(drama)
    merges = find_merges(commits)
    counts["merges"] = len(merges)
    for item in commits:
        item["kind"] = "commit"
    for item in opened + closed:
        item["kind"] = "issue"
    for item in prs_opened:
        item["kind"] = "PR"
    for item in merged:
        item["kind"] = "PR"
        item["merged"] = True
    docket_items = commits + opened + prs_opened + merged + closed
    serious = [d for d in drama if d.get("quip_type") != "quip"]
    quip_items = [d for d in drama if d.get("quip_type") == "quip"]
    # Charm sections, same as repo mode. No new-voices Post-its:
    # author mode is one user by definition.
    weather_text = repo_weather(commits, merges, opened)
    marriages = marriage_announcements(merges, seed=seed)
    letters = letters_to_editor(commits)
    missed = missed_connections(opened, closed, seed=seed)
    ads = classified_ads(seed=seed, md=mds[0] if mds else "")
    sections = [
        pullquote(quote),
        overheard_box(quip_items),
        section("Scandals & Corrections", serious),
        build_docket(docket_items, ticket_url),
        section("Merges", merges),
        section("From the Commit Ledger", commits, lead=True),
        section("Issues Opened", opened, brief=True),
        section("Pull Requests Opened", prs_opened, brief=True),
        section("Pull Requests Merged", merged, lead=True),
        section("Issues Closed", closed, brief=True),
        section("Voices From the Threads", comments),
    ]
    charms = [
        charm_box("Weather", [{"headline": "", "body": weather_text}],
                  style="weather"),
        charm_box("Marriages", marriages, style="marriage"),
        charm_box("Letters to the Editor", letters, style="letter"),
        charm_box("Missed Connections", missed, style="missed"),
        charm_box("Classifieds", ads, style="classified"),
        derby_box(commits, by="repo"),
    ]
    if week_days:
        pairs = [("commit", "commits", commits),
                 ("issue opened", "issues opened", opened),
                 ("pull request opened", "pull requests opened", prs_opened),
                 ("pull request merged", "pull requests merged", merged),
                 ("issue closed", "issues closed", closed),
                 ("merge", "merges", merges),
                 ("comment", "comments", comments)]
        sections.insert(1, day_by_day(pairs, week_days, span))
    sections = scatter_charms(sections, charms, seed)
    body = "\n".join(sections)
    if memory is not None and edition_key:
        memory.record(
            edition_key,
            quips=[quip_text(q) for q in quips],
            ads=[a.get("headline", "") for a in ads],
            contributors=[c.get("login") or c.get("byline", "")
                          for c in commits],
            lead_headline=(quote or {}).get("text", ""),
        )
    return {
        "title": user,
        "label": user,
        "years": years,
        "counts": counts,
        "body": body,
        "record": ("Compiled from the private record" if has_private
                   else "Compiled from the public record"),
        "subject": {"author": user},
    }


def card_bits(counts):
    """Short human stat phrases for the SVG card, skipping zeros."""
    bits = []
    n = counts.get("commits", 0)
    if n:
        bits.append("%d commit%s" % (n, "" if n == 1 else "s"))
    n = counts.get("merged", 0)
    if n:
        bits.append("%d PR%s merged" % (n, "" if n == 1 else "s"))
    n = counts.get("prs_opened", 0)
    if n:
        bits.append("%d PR%s opened" % (n, "" if n == 1 else "s"))
    n = counts.get("closed", 0)
    if n:
        bits.append("%d issue%s closed" % (n, "" if n == 1 else "s"))
    n = counts.get("opened", 0)
    if n:
        bits.append("%d issue%s opened" % (n, "" if n == 1 else "s"))
    return bits


CARD_SIZES = {"sm": (300, 85), "md": (600, 170), "lg": (900, 255)}


def render_paper_card(label, date_label, link_label, counts, size):
    """Newspaper-style SVG card. Pure static SVG, no scripts."""
    width, height = CARD_SIZES[size]
    stats = " · ".join(card_bits(counts)) or "a quiet day in the archives"
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="%d"'
        ' viewBox="0 0 600 170" role="img">'
        '<rect width="600" height="170" fill="#f5f1e6" stroke="#8a8272"'
        ' stroke-width="2"/>'
        '<text x="30" y="38" font-family="Georgia, serif" font-size="15"'
        ' letter-spacing="4" fill="#6b655a">THE DAILY COMMIT</text>'
        '<text x="30" y="82" font-family="Georgia, serif" font-size="34"'
        ' font-weight="bold" fill="#1c1a16">%s</text>'
        '<text x="30" y="114" font-family="Georgia, serif" font-size="16"'
        ' fill="#1c1a16">%s</text>'
        '<text x="30" y="140" font-family="Georgia, serif" font-size="14"'
        ' fill="#6b655a">%s</text>'
        '<text x="30" y="160" font-family="Georgia, serif" font-size="11"'
        ' fill="#8a8272">%s</text>'
        "</svg>"
        % (width, height, esc(label), esc(date_label), esc(stats),
           esc(link_label)))


def render_badge_card(counts):
    """Shields-style flat badge SVG with the headline stat."""
    bits = card_bits(counts)
    left, right = "daily commit", bits[0] if bits else "quiet day"
    lw = int(len(left) * 6.5 + 12)
    rw = int(len(right) * 6.5 + 12)
    return (
        '<svg xmlns="http://www.w3.org/2000/svg" width="%d" height="20"'
        ' role="img">'
        '<rect width="%d" height="20" fill="#555"/>'
        '<rect x="%d" width="%d" height="20" fill="#4c1"/>'
        '<text x="6" y="14" font-family="Verdana, sans-serif" font-size="11"'
        ' fill="#fff">%s</text>'
        '<text x="%d" y="14" font-family="Verdana, sans-serif" font-size="11"'
        ' fill="#fff">%s</text>'
        "</svg>"
        % (lw + rw, lw, lw, rw, esc(left), lw + 6, esc(right)))


def render_card(label, date_label, link_label, counts, size, style):
    if style == "badge":
        return render_badge_card(counts)
    return render_paper_card(label, date_label, link_label, counts, size)


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Generate an 'on this day' newspaper page: one or more "
                    "repositories, or one author's activity across GitHub.")
    parser.add_argument("repos", nargs="*",
                        help="Repositories as owner/repo (one or more)")
    parser.add_argument("--author", default="",
                        help="Author mode: the month-day in USER's activity, "
                             "across every repository they touched")
    parser.add_argument("--date", default="",
                        help="Month-day as MM-DD (default: today, local time)")
    parser.add_argument("--out", default="",
                        help="Output path (default: print a summary; "
                             "with --card, print the SVG)")
    parser.add_argument("--card", action="store_true",
                        help="Emit a standalone SVG card instead of the "
                             "HTML page, for embedding in README files")
    parser.add_argument("--card-size", default="md",
                        choices=("sm", "md", "lg"),
                        help="Card size (default: md)")
    parser.add_argument("--card-style", default="paper",
                        choices=("paper", "badge"),
                        help="Card style: newspaper card or shields-style "
                             "badge (default: paper)")
    parser.add_argument("--no-comments", action="store_true",
                        help="Skip the comments section")
    parser.add_argument("--local", default="",
                        help="Local mode: build the paper from the git "
                             "history in PATH (offline, no API calls)")
    parser.add_argument("--install-hook", action="store_true",
                        help="Install an opt-in post-commit hook in the "
                             "--local repo (default: the current "
                             "directory): every commit presses a fresh "
                             "paper and prints its link")
    parser.add_argument("--uninstall-hook", action="store_true",
                        help="Remove the tdc post-commit hook block")
    parser.add_argument("--share", action="store_true",
                        help="Publish the edition to here.now anonymously "
                             "and print the shareable link (24-hour expiry, "
                             "no login required)")
    parser.add_argument("--version", action="version",
                        version="the-daily-commit " + __version__)
    parser.add_argument("--week", action="store_true",
                        help="Weekly edition: Monday to Friday of the week "
                             "containing --date (or this week), instead of "
                             "one day")
    parser.add_argument("--week-url", default="",
                        help="Author mode only: link the daily edition to "
                             "its weekly edition at this URL")
    parser.add_argument("--ticket-url", default="",
                        help="Base URL for ticket keys (e.g. "
                             "https://tracker.example.com/browse): "
                             "keys like ABC-123 become links")
    parser.add_argument("--platform", default="",
                        choices=["", "github", "gitlab", "bitbucket",
                                 "gitea", "forgejo", "generic"],
                        help="Override platform auto-detection for the repo "
                             "host (for self-hosted or unusual forges)")
    parser.add_argument("--bitbucket-token", default="",
                        help="Bitbucket API token (default: "
                             "BITBUCKET_API_TOKEN env). With "
                             "--bitbucket-email, used as an app password "
                             "over HTTP Basic; otherwise as a Bearer token")
    parser.add_argument("--bitbucket-email", default="",
                        help="Bitbucket account email for HTTP Basic auth "
                             "(default: BITBUCKET_EMAIL env)")
    parser.add_argument("--gitlab-token", default="",
                        help="GitLab personal access token (default: "
                             "GITLAB_API_TOKEN env). With --gitlab-email, "
                             "used as the password over HTTP Basic; "
                             "otherwise sent as a Private-Token header")
    parser.add_argument("--gitlab-email", default="",
                        help="GitLab account email for HTTP Basic auth "
                             "(default: GITLAB_EMAIL env)")
    parser.add_argument("--gitlab-url", default="",
                        help="GitLab instance base URL for self-hosted "
                             "servers (default: GITLAB_URL env or "
                             "https://gitlab.com)")
    args = parser.parse_args(argv)

    if args.author and args.repos:
        parser.error("--author cannot be combined with repositories")
    if args.local and (args.author or args.repos):
        parser.error("--local cannot be combined with repositories or "
                     "--author")
    if args.local and args.platform:
        parser.error("--local reads the git history directly; "
                     "--platform does not apply")
    if args.install_hook or args.uninstall_hook:
        if not args.local:
            args.local = "."
        if args.install_hook:
            install_hook(args.local)
        else:
            uninstall_hook(args.local)
        return
    if not args.author and not args.repos and not args.local:
        parser.error("give one or more owner/repo repositories, "
                     "or --author USER, or --local PATH")
    if args.week_url and not args.author:
        parser.error("--week-url needs --author")
    if args.card and args.share:
        parser.error("--card cannot be combined with --share")
    if args.platform == "bitbucket" and args.author:
        parser.error("--platform bitbucket does not support --author: "
                     "author mode needs the GitHub search API")
    if args.platform == "bitbucket":
        for repo in args.repos:
            if "/" not in repo:
                parser.error("--platform bitbucket needs repositories as "
                             "workspace/repo-slug, got %r" % repo)
    if args.platform == "gitlab" and args.author:
        parser.error("--platform gitlab does not support --author: "
                     "author mode needs the GitHub search API")
    if args.platform == "gitlab":
        for repo in args.repos:
            if "/" not in repo:
                parser.error("--platform gitlab needs repositories as "
                             "namespace/project-slug, got %r" % repo)

    now = dt.datetime.now()
    if args.date:
        target = dt.datetime.strptime("%d-%s" % (now.year, args.date),
                                      "%Y-%m-%d")
    else:
        target = now
    if args.week:
        monday = target - dt.timedelta(days=target.weekday())
        days = [monday + dt.timedelta(days=i) for i in range(5)]
        mds = [d.strftime("%m-%d") for d in days]
        week_days = [(d.strftime("%m-%d"),
                      d.strftime("%A, %B %d")) for d in days]
        first, last = days[0], days[-1]
        if first.month == last.month:
            md_long = "%s %d-%d, %d" % (first.strftime("%B"), first.day,
                                        last.day, first.year)
        elif first.year == last.year:
            md_long = "%s %d to %s %d, %d" % (
                first.strftime("%B"), first.day,
                last.strftime("%B"), last.day, last.year)
        else:
            md_long = "%s %d, %d to %s %d, %d" % (
                first.strftime("%B"), first.day, first.year,
                last.strftime("%B"), last.day, last.year)
    else:
        md = target.strftime("%m-%d")
        mds = [md]
        week_days = []
        md_long = target.strftime("%B %d")

    # Cross-edition memory: deprioritizes quips that ran recently.
    # The state file lives next to generate.py locally; in CI the
    # daily workflow restores it from the published site before the
    # build and republishes the updated file with the site.
    memory = EditionMemory()
    key_suffix = ":week" if args.week else ""
    if args.author:
        edition_key = "author:%s:%s%s" % (args.author, mds[0], key_suffix)
    elif args.local:
        edition_key = "local:%s:%s%s" % (os.path.abspath(args.local),
                                         mds[0], key_suffix)
    else:
        edition_key = "repo:%s:%s%s" % (",".join(args.repos), mds[0],
                                        key_suffix)

    if args.author:
        edition = gather_author(args.author, mds, week_days,
                                ticket_url=args.ticket_url,
                                memory=memory, edition_key=edition_key)
    elif args.local:
        try:
            edition = gather_local(args.local, mds, args.no_comments,
                                   week_days, ticket_url=args.ticket_url,
                                   memory=memory, edition_key=edition_key)
        except RuntimeError as exc:
            parser.error(str(exc))
    elif args.platform == "bitbucket":
        resolve_bb_auth(args.bitbucket_email, args.bitbucket_token)
        edition = gather_repos(args.repos, mds, args.no_comments,
                               week_days, ticket_url=args.ticket_url,
                               memory=memory, edition_key=edition_key,
                               bitbucket=True)
    elif args.platform == "gitlab":
        resolve_gl_auth(args.gitlab_email, args.gitlab_token,
                        args.gitlab_url)
        edition = gather_repos(args.repos, mds, args.no_comments,
                               week_days, ticket_url=args.ticket_url,
                               memory=memory, edition_key=edition_key,
                               gitlab=True)
    else:
        edition = gather_repos(args.repos, mds, args.no_comments,
                               week_days, ticket_url=args.ticket_url,
                               memory=memory, edition_key=edition_key)

    if args.card:
        if args.author:
            link = "github.com/%s" % args.author
        elif args.local:
            link = ""
        else:
            link = "github.com/%s" % args.repos[0]
        svg = render_card(edition["label"], md_long, link,
                          edition["counts"], args.card_size,
                          args.card_style)
        if args.out:
            with open(args.out, "w", encoding="utf-8") as f:
                f.write(svg)
        else:
            print(svg)
        return

    body = edition["body"]
    if not body.strip():
        body = '<p class="quiet">A quiet day in the archives.</p>'
    if args.week_url:
        body = ('<p class="weeklink"><a href="%s">This week in %s →</a></p>\n'
                % (esc(args.week_url), esc(args.author))) + body

    script_dir = os.path.dirname(os.path.abspath(__file__))
    with open(os.path.join(script_dir, "template.html"), encoding="utf-8") as f:
        template = f.read()
    if args.platform == "bitbucket" and not args.author:
        title_link = _bb_title_link(edition["title"])
    elif args.platform == "gitlab" and not args.author:
        title_link = _gl_title_link(edition["title"], _gl_web_base)
    else:
        title_link = _title_link(edition["title"])
    page = (template
            .replace("{{TITLE}}", esc(edition["title"]))
            .replace("{{TITLE_LINK}}", title_link)
            .replace("{{KICKER}}", "A weekly chronicle of repository history"
                     if args.week else "A daily chronicle of repository history")
            .replace("{{DATELINE}}", esc(md_long))
            .replace("{{CLOCK_FALLBACK}}", dt.datetime.now().strftime("%I:%M %p"))
            .replace("{{RECORD}}", edition["record"])
            .replace("{{LEDE}}", esc(build_lede(edition["label"], md_long,
                                               edition["counts"],
                                               edition["years"],
                                               week=args.week)))
            .replace("{{XKCD}}", xkcd_link())
            .replace("{{BODY}}", body))

    out_path = args.out
    if args.share and not out_path:
        fd, out_path = tempfile.mkstemp(suffix=".html",
                                        prefix="daily-commit-")
        os.close(fd)
    if out_path:
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(page)
    share_url = share_html(out_path) if args.share else ""
    summary = {"date": mds[0] if len(mds) == 1 else "%s..%s" % (mds[0],
                                                               mds[-1]),
               "counts": edition["counts"],
               "out": out_path or "(stdout summary only)",
               "share": share_url or None}
    summary.update(edition["subject"])
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
