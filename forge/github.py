"""Kleiner GitHub-Client."""
from typing import Any, List, Optional

import aiohttp

API = "https://api.github.com"


class GitHubError(Exception):
    def __init__(self, status: int, text: str):
        super().__init__(f"GitHub {status}: {text[:300]}")
        self.status = status


class GitHub:
    def __init__(self, session: aiohttp.ClientSession, token: str):
        self.session = session
        self.headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "forge-bot"}
        if token:
            self.headers["Authorization"] = f"Bearer {token}"

    async def request(self, method: str, path: str, json: Any = None, **params) -> Any:
        async with self.session.request(method, f"{API}{path}", headers=self.headers, params=params or None, json=json,
                                        timeout=aiohttp.ClientTimeout(total=30)) as r:
            if r.status == 202:
                return None             # GitHub rechnet noch (Statistiken)
            if r.status == 204:
                return {}
            if r.status >= 400:
                raise GitHubError(r.status, await r.text())
            return await r.json()

    async def get(self, path: str, **params) -> Any:
        return await self.request("GET", path, **params)

    async def commits(self, repo: str, branch: str, n: int = 30, since: Optional[str] = None, until: Optional[str] = None) -> List[dict]:
        params = {"sha": branch, "per_page": n}
        if since:
            params["since"] = since
        if until:
            params["until"] = until
        return await self.get(f"/repos/{repo}/commits", **params) or []

    async def commit(self, repo: str, sha: str) -> dict:
        return await self.get(f"/repos/{repo}/commits/{sha}")

    async def pulls(self, repo: str) -> List[dict]:
        return await self.get(f"/repos/{repo}/pulls", state="all", sort="updated", direction="desc", per_page=30) or []

    async def issues(self, repo: str) -> List[dict]:
        items = await self.get(f"/repos/{repo}/issues", state="all", sort="updated", direction="desc", per_page=30) or []
        return [i for i in items if "pull_request" not in i]

    async def compare(self, repo: str, base: str, head: str) -> Optional[dict]:
        try:
            return await self.get(f"/repos/{repo}/compare/{base}...{head}")
        except GitHubError as e:
            if e.status == 404:
                return None
            raise

    async def activity(self, repo: str) -> Optional[List[dict]]:
        """Commits je Tag, letzte 52 Wochen. None = GitHub rechnet noch, später nochmal fragen."""
        return await self.get(f"/repos/{repo}/stats/commit_activity")

    async def open_pr(self, repo: str, head: str, base: str, title: str, body: str) -> dict:
        return await self.request("POST", f"/repos/{repo}/pulls", json={"title": title, "head": head, "base": base, "body": body})

    async def find_pr(self, repo: str, head: str) -> Optional[dict]:
        owner = repo.split("/")[0]
        prs = await self.get(f"/repos/{repo}/pulls", head=f"{owner}:{head}", state="open") or []
        return prs[0] if prs else None

    async def update_pr(self, repo: str, number: int, **fields) -> dict:
        return await self.request("PATCH", f"/repos/{repo}/pulls/{number}", json=fields)

    async def merge_pr(self, repo: str, number: int, title: str) -> dict:
        return await self.request("PUT", f"/repos/{repo}/pulls/{number}/merge", json={"merge_method": "squash", "commit_title": title})

    async def delete_branch(self, repo: str, branch: str):
        try:
            await self.request("DELETE", f"/repos/{repo}/git/refs/heads/{branch}")
        except GitHubError as e:
            if e.status not in (404, 422):
                raise

    async def repo(self, repo: str) -> Optional[dict]:
        try:
            return await self.get(f"/repos/{repo}")
        except GitHubError as e:
            if e.status == 404:
                return None
            raise

    async def create_repo(self, name: str, private: bool = True) -> dict:
        return await self.request("POST", "/user/repos", json={"name": name, "private": private, "auto_init": True})
