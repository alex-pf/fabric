"""Карточки доски Projects v2: общий код диспетчера и этапов (ADR-0004)."""
from __future__ import annotations
import re

ITEM_QUERY = """
query($issueId: ID!) {
  node(id: $issueId) {
    ... on Issue {
      projectItems(first: 20) {
        nodes { id project { id } fieldValueByName(name: "Status") { ... on ProjectV2ItemFieldSingleSelectValue { name } } }
      }
    }
  }
}
"""

FIELD_QUERY = """
query($projectId: ID!) {
  node(id: $projectId) {
    ... on ProjectV2 { field(name: "Status") { ... on ProjectV2SingleSelectField { id options { id name } } } }
  }
}
"""

MOVE = """
mutation($projectId: ID!, $itemId: ID!, $fieldId: ID!, $optionId: String!) {
  updateProjectV2ItemFieldValue(input: {projectId: $projectId, itemId: $itemId, fieldId: $fieldId,
                                        value: {singleSelectOptionId: $optionId}}) { clientMutationId }
}
"""

ITEMS_QUERY = """
query($projectId: ID!, $after: String) {
  node(id: $projectId) {
    ... on ProjectV2 {
      items(first: 50, after: $after) {
        totalCount
        pageInfo { hasNextPage endCursor }
        nodes {
          id type
          fieldValueByName(name: "Status") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
          content {
            __typename
            ... on Issue { id number title url state stateReason closedAt author { login } repository { name visibility owner { login } } }
          }
        }
      }
    }
  }
}
"""

# PR, ссылку на который нашёл issue (events CROSS_REFERENCE).
LINKED_PR_QUERY = """
query($issueId: ID!) {
  node(id: $issueId) {
    ... on Issue {
      timelineItems(first: 20, itemTypes: [CROSS_REFERENCED_EVENT]) {
        nodes {
          ... on CrossReferencedEvent {
            source { ... on PullRequest {
              number state url baseRefName headRefName headRefOid author { login }
              repository { nameWithOwner } headRepository { nameWithOwner }
              closingIssuesReferences(first: 2) { nodes { number repository { nameWithOwner } } }
            } }
          }
        }
      }
    }
  }
}
"""


def status_of(item: dict) -> str:
    return (item.get("fieldValueByName") or {}).get("name") or ""


def fetch_snapshot(gh, board: str) -> tuple[list, bool]:
    """Все карточки-issue доски. Доска недоступна — исключение: тик должен падать громко."""
    after, items, cursors = None, [], set()
    complete, ids, expected = True, set(), None
    while True:
        node = gh.graphql(ITEMS_QUERY, {"projectId": board, "after": after}).get("node")
        if node is None:
            raise BoardError(f"доска {board} недоступна: проверь доступ бота")
        page = node["items"]
        if after is None:
            expected = page.get('totalCount')
        if type(expected) is not int or page.get('totalCount') != expected:
            complete = False
        for item in page['nodes']:
            if not item or item.get('type') == 'REDACTED' or not item.get('content'):
                complete = False
                continue
            ids.add(item['id'])
            if item['content'].get('repository'):
                items.append(item)
            elif item.get('type') not in ('DRAFT_ISSUE', 'PULL_REQUEST'):
                complete = False
        if page['pageInfo']['hasNextPage'] is False:
            return items, complete and len(ids) == expected
        after = page['pageInfo']['endCursor']
        if not after or after in cursors or page['pageInfo']['hasNextPage'] is not True:
            raise BoardError('неполная пагинация доски')
        cursors.add(after)


def fetch_items(gh, board: str) -> list:
    return fetch_snapshot(gh, board)[0]


def closes_only(pr, repo, number):
    links = pr['closingIssuesReferences']['nodes']
    return (len(links) == 1 and links[0]['number'] == number
            and links[0]['repository']['nameWithOwner'] == repo)


def linked_open_pr(gh, issue_node_id: str, repo: str, number: int, bot: str):
    nodes = (gh.graphql(LINKED_PR_QUERY, {"issueId": issue_node_id}).get("node") or {}).get("timelineItems", {}).get("nodes", [])
    matches = {}
    for ev in nodes:
        pr = (ev or {}).get("source") or {}
        if (pr.get("state") == "OPEN" and (pr.get('author') or {}).get('login') == bot
                and pr['repository']['nameWithOwner'] == (pr['headRepository'] or {}).get('nameWithOwner') == repo
                and pr['baseRefName'] == 'main' and re.fullmatch(rf'feature/{number}-[a-z0-9][a-z0-9-]{{0,59}}', pr['headRefName'])
                and re.fullmatch('[a-f0-9]{40}', pr['headRefOid']) and closes_only(pr, repo, number)):
            matches[pr['number']] = pr
    return next(iter(matches.values())) if len(matches) == 1 else None


# Колонка ревью называется по-разному на досках продуктов и фабрики.
REVIEW = ('Need Review', 'In Review')


class BoardError(RuntimeError):
    pass


def issue_item(gh, board: str, issue_node_id: str) -> tuple[str, str]:
    """(item id, текущий статус) карточки issue на доске `board`."""
    nodes = gh.graphql(ITEM_QUERY, {'issueId': issue_node_id})['node']['projectItems']['nodes']
    for node in nodes:
        if node['project']['id'] == board:
            return node['id'], (node.get('fieldValueByName') or {}).get('name') or ''
    raise BoardError('issue нет на доске продукта')


def move(gh, board: str, item_id: str, columns) -> str:
    """Переводит карточку в первую существующую колонку из `columns`; возвращает её имя."""
    columns = (columns,) if isinstance(columns, str) else tuple(columns)
    field = gh.graphql(FIELD_QUERY, {'projectId': board})['node']['field']
    by_name = {o['name'].lower(): o for o in field['options']}
    option = next((by_name[c.lower()] for c in columns if c.lower() in by_name), None)
    if option is None:
        raise BoardError(f'на доске нет колонки {" / ".join(columns)}')
    gh.graphql(MOVE, {'projectId': board, 'itemId': item_id, 'fieldId': field['id'], 'optionId': option['id']})
    return option['name']
