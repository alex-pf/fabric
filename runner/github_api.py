"""Минимальный клиент GitHub REST/GraphQL для кода этапов в Actions (без зависимостей)."""
from __future__ import annotations

import json
import urllib.error
import urllib.request

API = 'https://api.github.com'


class GitHubError(RuntimeError):
    def __init__(self, status: int, message: str):
        super().__init__(f'GitHub API {status}: {message}')
        self.status = status


class GitHub:
    def __init__(self, token: str, api: str = API):
        if not token:
            raise ValueError('не задан токен GitHub')
        self._token = token
        self.api = api

    def _request(self, method: str, url: str, payload=None):
        req = urllib.request.Request(url, method=method,
                                     data=None if payload is None else json.dumps(payload).encode(),
                                     headers={'Accept': 'application/vnd.github+json',
                                              'X-GitHub-Api-Version': '2022-11-28',
                                              'Content-Type': 'application/json'})
        req.add_unredirected_header('Authorization', f'Bearer {self._token}')
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                body = resp.read()
        except urllib.error.HTTPError as exc:
            with exc:
                detail = exc.read(2000).decode('utf-8', 'replace')
            try:
                detail = json.loads(detail).get('message', '')
            except ValueError:
                detail = ''
            raise GitHubError(exc.code, detail or exc.reason) from None
        return json.loads(body) if body else {}

    def rest(self, method: str, path: str, payload=None):
        return self._request(method, self.api + path, payload)

    def paged(self, path: str) -> list:
        sep = '&' if '?' in path else '?'
        result, page, seen = [], 1, set()
        while True:
            batch = self.rest('GET', f'{path}{sep}per_page=100&page={page}')
            if not isinstance(batch, list) or len(batch) > 100:
                raise GitHubError(200, 'неверный формат страницы GitHub')
            result.extend(batch)
            if len(batch) < 100:
                return result
            # Не выдавать повтор предыдущей страницы за полную историю.
            signature = tuple((item.get('id'), item.get('number')) for item in batch)
            if signature in seen:
                raise GitHubError(200, 'повтор страницы GitHub')
            seen.add(signature)
            page += 1

    def graphql(self, query: str, variables: dict) -> dict:
        data = self._request('POST', self.api + '/graphql', {'query': query, 'variables': variables})
        if data.get('errors'):
            raise GitHubError(200, '; '.join(e.get('message', '?') for e in data['errors'])[:500])
        return data['data']
