"""Транспорт блокировок: GitHub хранит вопрос, Mattermost — приватный тред."""
import json
from pathlib import Path
import urllib.request

MARK = '<!-- fabric:needs-human -->'


def issue_key(item):
    issue = item['content']
    repo = issue['repository']
    return f"{repo['owner']['login']}/{repo['name']}#{issue['number']}"


def history(api, key):
    repo, num = key.split('#')
    result = []
    page = 1
    while True:
        batch = api('GET', f'/repos/{repo}/issues/{num}/comments?per_page=100&page={page}')
        result.extend(batch)
        if len(batch) < 100:
            return sorted(result, key=lambda c: c['id'])
        page += 1


def question(comments):
    for c in reversed(comments):
        first, _, body = c['body'].strip().partition('\n')
        if c['user']['login'] == 'pfbot13' and first.rstrip() == MARK and body.strip():
            return c['id'], body.strip()
    return None


class Mattermost:
    def __init__(self, path):
        env = dict(s.strip().split('=', 1) for s in Path(path).read_text().splitlines()
                   if '=' in s and not s.lstrip().startswith('#'))
        self.base = env['MM_URL'].rstrip('/') + '/api/v4'
        self.token = env['MM_BOT_TOKEN']
        self.alex = env['MM_ALEX_USER_ID']

    def request(self, path, body=None):
        req = urllib.request.Request(self.base + path, headers={
            'Authorization': 'Bearer ' + self.token, 'Content-Type': 'application/json'},
            data=None if body is None else json.dumps(body).encode())
        with urllib.request.urlopen(req, timeout=15) as result:
            return json.load(result)

    def notify(self, key, ident, problem):
        return self.post(f'{key}:{ident}', f'{key}: нужен ответ человека.\n\n{problem[:10000]}\n\n'
                         'Ответьте в этом треде или в issue.')

    def post(self, marker, message):
        """Личное сообщение владельцу, не больше одного на marker. Возвращает (channel, post id)."""
        bot = self.request('/users/me')['id']
        channel = self.request('/channels/direct', [bot, self.alex])['id']
        # После сбоя между POST и записью состояния находим уже отправленный DM.
        page = 0
        while True:
            batch = self.request(f'/channels/{channel}/posts?page={page}&per_page=100')
            for post in batch['posts'].values():
                if (post['user_id'] == bot and post['channel_id'] == channel and not post.get('root_id')
                        and (post.get('props') or {}).get('fabric_block') == marker):
                    return channel, post['id']
            if len(batch['order']) < 100:
                break
            page += 1
        post = self.request('/posts', {'channel_id': channel, 'props': {'fabric_block': marker},
                                       'message': message})
        return channel, post['id']

    def reply(self, channel, root):
        posts = self.request(f'/posts/{root}/thread')['posts'].values()
        for p in sorted(posts, key=lambda p: (p.get('create_at', 0), p['id'])):
            if (p['user_id'] == self.alex and p.get('root_id') == root and p['channel_id'] == channel
                    and not p.get('delete_at') and p.get('message', '').strip()):
                return {'source': 'Mattermost', 'id': p['id'], 'text': p['message']}

