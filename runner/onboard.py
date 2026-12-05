"""Project onboarding CLI; credentials come only from the operator environment."""

import argparse
import base64
import json
import os
import re
import sys
from contextlib import contextmanager
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4


class Blocked(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    # Never forward a bearer credential to a redirect target.
    def redirect_request(self, *args):
        return None


class API:
    def __init__(self, base, env):
        self.base = base.rstrip("/")
        self.token = os.environ.get(env)
        if not self.token:
            raise Blocked(f"Нет {env}; передайте через защищённое окружение")
        self.http = build_opener(NoRedirect())

    def __call__(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = Request(
            f"{self.base}/{path}",
            method=method,
            data=data,
            headers={
                "Authorization": "Bearer " + self.token,
                "Content-Type": "application/json",
                "User-Agent": "Fabric-onboarding",
            },
        )
        with self.http.open(req, timeout=20) as res:
            raw = res.read()
        return json.loads(raw) if raw else None


def require(ok, message="результат не подтверждён повторным чтением"):
    if not ok:
        raise Blocked(message)


@contextmanager
def step(right, resource, owner):
    try:
        yield
    except (
        Blocked,
        OSError,
        HTTPException,
        URLError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        AttributeError,
    ) as e:
        if isinstance(e, HTTPError):
            e.close()
        reason = (
            f"HTTP {e.code}"
            if isinstance(e, HTTPError)
            else str(e)
            if isinstance(e, Blocked)
            else type(e).__name__
        )
        raise Blocked(f"{right}; ресурс: {resource}; владелец: {owner}; {reason}") from None


def gql(api, query, **variables):
    result = api("POST", "graphql", {"query": query, "variables": variables})
    require(not result.get("errors"), "ошибка GraphQL")
    return result["data"]["node"] if "node" in result["data"] else result["data"]


def access(repo, project, project_owner, client, dev, c, d, pilot=False):
    owner = repo.split("/")[0]
    path = "repos/" + repo
    require(client.lower() != dev.lower(), "Нужны разные личности заказчика и developer")
    for role, name, api in [("customer", client, c), ("developer", dev, d)]:
        with step(role + ": identity", repo, owner):
            require(api("GET", "user")["login"].lower() == name.lower(), "не та личность")
    for role, api in [("customer", c), ("developer", d)]:
        with step(
            role + ": issues/read" + (" + contents/write" if role == "developer" else ""),
            repo,
            owner,
        ):
            r = api("GET", path)
            require(
                r["full_name"].lower() == repo.lower() and r["has_issues"] and not r["archived"]
            )
            require(r["permissions"]["admin"] is False, "администратор не подходит для проверки")
            if role == "developer":
                require(r["permissions"]["push"], "нет записи в репозиторий")
    with step("developer: project/write", project, project_owner):
        board = gql(
            d,
            "query($id:ID!){node(id:$id){... on ProjectV2{id url closed viewerCanUpdate owner{... on User{login} ... on Organization{login}}}}}",
            id=project,
        )
        require(
            board
            and board["id"] == project
            and board["owner"]["login"].lower() == project_owner.lower()
            and not board["closed"]
            and board["viewerCanUpdate"]
        )
    if not pilot:
        return {"result": "preflight_only", "project": board["url"], "live_writes_confirmed": False}
    tag = "fabric-pilot-" + uuid4().hex
    # Print the run key before writing: an ambiguous timeout must not trigger a replay.
    print(f"Пилот {repo}: {tag}", file=sys.stderr, flush=True)
    with step("customer: issues/create", repo, owner):
        issue = c("POST", path + "/issues", {"title": tag, "body": "Проверка подключения Fabric."})
        ip = path + "/issues/" + str(issue["number"])
        i = c("GET", ip)
        require(i["title"] == tag and i["user"]["login"].lower() == client.lower())
    with step("developer: issues/edit", i["html_url"], owner):
        edited = tag + ": проверено developer"
        d("PATCH", ip, {"body": edited})
        require(d("GET", ip)["body"] == edited)
    with step("developer: issues/comment", i["html_url"], owner):
        note = d("POST", ip + "/comments", {"body": tag})
        note = d("GET", path + "/issues/comments/" + str(note["id"]))
        require(note["user"]["login"].lower() == dev.lower() and note["body"] == tag)
    with step("developer: project/add-item", board["url"], board["owner"]["login"]):
        item = gql(
            d,
            "mutation($p:ID!,$i:ID!){addProjectV2ItemById(input:{projectId:$p,contentId:$i}){item{id}}}",
            p=project,
            i=i["node_id"],
        )["addProjectV2ItemById"]["item"]["id"]
        actual = gql(
            d,
            "query($id:ID!){node(id:$id){... on ProjectV2Item{project{id} content{... on Issue{id}}}}}",
            id=item,
        )
        require(actual["project"]["id"] == project and actual["content"]["id"] == i["node_id"])
    with step("developer: contents/branch", repo, owner):
        base = r["default_branch"]
        parent = d("GET", path + "/commits/" + quote(base, safe=""))
        d("POST", path + "/git/refs", {"ref": "refs/heads/" + tag, "sha": parent["sha"]})
        require(d("GET", path + "/git/ref/heads/" + tag)["object"]["sha"] == parent["sha"])
        commit = d(
            "PUT",
            path + "/contents/" + tag + ".md",
            {
                "message": tag,
                "branch": tag,
                "content": base64.b64encode((tag + "\n").encode()).decode(),
            },
        )["commit"]["sha"]
        require(d("GET", path + "/git/ref/heads/" + tag)["object"]["sha"] == commit)
    with step("developer: pull_requests/create", repo, owner):
        pr = d(
            "POST",
            path + "/pulls",
            {"head": tag, "base": base, "title": tag, "draft": True, "body": i["html_url"]},
        )
        pr = d("GET", path + "/pulls/" + str(pr["number"]))
        require(
            pr["user"]["login"].lower() == dev.lower()
            and pr["draft"]
            and pr["head"]["sha"] == commit
            and pr["base"]["ref"] == base
        )
    return {
        "result": "pilot_verified",
        "issue": i["html_url"],
        "project_item": item,
        "branch": tag,
        "pr": pr["html_url"],
    }


def lookup(api, path):
    try:
        return api("GET", path)
    except HTTPError as e:
        if e.code != 404:
            raise
        e.close()
        return None


def managed_post(api, ch, marker, message, bot):
    after = ""
    seen = set()
    found = None
    while True:
        page = api("GET", f"channels/{ch}/posts?per_page=100" + after)
        ids = page["order"]
        for pid in ids:
            require(pid not in seen, "нестабильная пагинация; повторите проверку")
            seen.add(pid)
            post = page["posts"][pid]
            if post["message"].split("\n", 1)[0] == marker:
                require(
                    found is None
                    and post["channel_id"] == ch
                    and post["user_id"] == bot
                    and post["message"] == message,
                    "конфликт закрепления: проверьте сообщения вручную",
                )
                found = pid
        if len(ids) < 100:
            return found
        after = "&before=" + quote(ids[-1], safe="")


def channel(api, team, slug, client, dev, repo, board):
    marker = "Fabric: " + repo
    message = f"{marker}\nhttps://github.com/{repo}\n{board}"
    owner = f"ответственный за команду {team}"
    with step("Mattermost: чтение команды и приватного канала", f"{team}/{slug}", owner):
        me = api("GET", "users/me")
        require(
            "system_admin" not in me["roles"].split(), "не используйте глобального администратора"
        )
        tid = api("GET", "teams/name/" + team)["id"]
        by_name = f"teams/{tid}/channels/name/{slug}"

        def check(c):
            require(
                c
                and c["type"] == "P"
                and c["team_id"] == tid
                and c["name"] == slug
                and not c["delete_at"]
                and c["purpose"] == marker,
                "нужен активный приватный канал именно этого проекта",
            )

        existing = lookup(api, by_name)
        if existing is not None:
            check(existing)
    with step("Mattermost: чтение участников команды", team, owner):
        actors = set()
        for name in (client, dev):
            u = api("GET", "users/username/" + name)
            require(not u["delete_at"] and u["username"] == name)
            uid = u["id"]
            m = api("GET", f"teams/{tid}/members/{uid}")
            require(m["team_id"] == tid and m["user_id"] == uid and not m["delete_at"])
            actors.add(uid)
        require(len(actors) == 2, "нужны разные участники")
    with step("Mattermost: создание приватного канала", f"{team}/{slug}", owner):
        if existing is None:
            existing = api(
                "POST",
                "channels",
                {
                    "team_id": tid,
                    "name": slug,
                    "display_name": slug,
                    "type": "P",
                    "purpose": marker,
                },
            )
        ch = existing["id"]
        exact = api("GET", by_name)
        check(exact)
        require(exact["id"] == ch)
    with step("Mattermost: состав приватного канала", slug, owner):
        allowed = actors | {me["id"]}

        def members():
            # Four or more is already a conflict, so one page suffices.
            entries = api("GET", f"channels/{ch}/members?page=0&per_page=100")
            ids = {x["user_id"] for x in entries}
            require(
                me["id"] in ids and ids <= allowed and len(ids) == len(entries),
                "неожиданный состав: исправьте вручную",
            )
            return ids

        for uid in sorted(allowed - members()):
            api("POST", f"channels/{ch}/members", {"user_id": uid})
        require(members() == allowed)
    with step("Mattermost: публикация и закрепление ссылок", slug, owner):
        pid = managed_post(api, ch, marker, message, me["id"])
        if not pid:
            pid = api("POST", "posts", {"channel_id": ch, "message": message})["id"]
        require(managed_post(api, ch, marker, message, me["id"]) == pid)
        pins = f"channels/{ch}/pinned"
        if pid not in api("GET", pins)["order"]:
            api("POST", f"posts/{pid}/pin")
        require(pid in api("GET", pins)["order"])
        final = api("GET", by_name)
        check(final)
        require(final["id"] == ch)
        require(members() == allowed)
    return {
        "result": "channel_verified",
        "channel_id": ch,
        "post_id": pid,
        "members": sorted(allowed),
    }


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    subs = p.add_subparsers(dest="operation", required=True)
    github = subs.add_parser("github")
    mm = subs.add_parser("mattermost")
    for sub in (github, mm):
        for arg in ("repo", "customer", "developer"):
            sub.add_argument("--" + arg, required=True)
    github.add_argument("--project-owner", required=True)
    github.add_argument("--project-id", required=True)
    github.add_argument(
        "--pilot",
        action="store_true",
        help="создать реальные свидетельства в согласованной песочнице",
    )
    for arg in ("server", "team", "channel", "board-url"):
        mm.add_argument("--" + arg, required=True)
    a = p.parse_args(argv)
    try:
        require(
            re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9_.-]+", a.repo)
            and a.repo.split("/")[1] not in {".", ".."},
            "неверный owner/repo",
        )
        for value in (a.customer, a.developer):
            require(
                re.fullmatch(r"[\w.-]+", value, re.ASCII) and value not in {".", ".."},
                "неверный логин",
            )
        if a.operation == "github":
            require(re.fullmatch(r"PVT_[A-Za-z0-9_-]+", a.project_id), "нужен node ID проекта")
            result = access(
                a.repo,
                a.project_id,
                a.project_owner,
                a.customer,
                a.developer,
                API("https://api.github.com", "FABRIC_CUSTOMER_GH_TOKEN"),
                API("https://api.github.com", "FABRIC_DEVELOPER_GH_TOKEN"),
                a.pilot,
            )
        else:
            url = urlsplit(a.server)
            require(
                url.scheme == "https"
                and url.hostname
                and not url.username
                and not url.password
                and not url.query
                and not url.fragment
                and url.path in ("", "/"),
                "нужен HTTPS origin Mattermost",
            )
            require(
                all(re.fullmatch(r"[a-z0-9][a-z0-9_-]+", x) for x in (a.team, a.channel)),
                "неверное имя команды/канала",
            )
            require(
                re.fullmatch(
                    r"https://github\.com/(users|orgs)/[A-Za-z0-9-]+/projects/[1-9][0-9]*",
                    a.board_url,
                ),
                "нужна ссылка на GitHub Project",
            )
            result = channel(
                API(a.server.rstrip("/") + "/api/v4", "FABRIC_MM_TOKEN"),
                a.team,
                a.channel,
                a.customer,
                a.developer,
                a.repo,
                a.board_url,
            )
        print(json.dumps(result, ensure_ascii=False))
    except (Blocked, ValueError) as e:
        print(f"Остановлено: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
