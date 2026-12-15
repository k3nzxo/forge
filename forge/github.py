"""Kleiner GitHub-Client: nur lesen."""
from typing import Any, List, Optional

import aiohttp

API = "https://api.github.com"


class GitHubError(Exception):
    def __init__(self, status: int, text: str):
        super().__init__(f"GitHub {status}: {text[:200]}")
        self.status = status


class GitHub:
    def __init__(self, session: aiohttp.ClientSession, token: str):
        self.session = session
        self.headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "forge-bot"}
        if token:
            self.headers["Authorization"] = f"Bearer {token}"

    async def get(self, path: str, **params) -> Any:
        async with self.session.get(f"{API}{path}", headers=self.headers, params=params,
                                    timeout=aiohttp.ClientTimeout(total=20)) as r:
            if r.status >= 400:
                raise GitHubError(r.status, await r.text())
            return await r.json()

    async def commits(self, repo: str, branch: str, n: int = 30) -> List[dict]:
        return await self.get(f"/repos/{repo}/commits", sha=branch, per_page=n)

    async def pulls(self, repo: str) -> List[dict]:
        return await self.get(f"/repos/{repo}/pulls", state="all", sort="updated", direction="desc", per_page=30)

    async def issues(self, repo: str) -> List[dict]:
        items = await self.get(f"/repos/{repo}/issues", state="all", sort="updated", direction="desc", per_page=30)
        return [i for i in items if "pull_request" not in i]

    async def compare(self, repo: str, base: str, head: str) -> Optional[dict]:
        try:
            return await self.get(f"/repos/{repo}/compare/{base}...{head}")
        except GitHubError as e:
            if e.status == 404:
                return None
            raise
