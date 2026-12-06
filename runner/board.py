"""Карточки доски Projects v2: общий код диспетчера и этапов (ADR-0004)."""
from __future__ import annotations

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
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          fieldValueByName(name: "Status") { ... on ProjectV2ItemFieldSingleSelectValue { name } }
          content {
            ... on Issue { id number title url repository { name visibility owner { login } } }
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
            source { ... on PullRequest { number state url } }
          }
        }
      }
    }
  }
}
"""


def status_of(item: dict) -> str:
    return (item.get("fieldValueByName") or {}).get("name") or ""


def fetch_items(gh, board: str) -> list:
    """Все карточки-issue доски. Доска недоступна — исключение: тик должен падать громко."""
    after, items = None, []
    while True:
        node = gh.graphql(ITEMS_QUERY, {"projectId": board, "after": after}).get("node")
        if node is None:
            raise BoardError(f"доска {board} недоступна: проверь доступ бота")
        page = node["items"]
        items.extend(it for it in page["nodes"] if (it.get("content") or {}).get("repository"))
        if not page["pageInfo"]["hasNextPage"]:
            return items
        after = page["pageInfo"]["endCursor"]


def linked_open_pr(gh, issue_node_id: str):
    nodes = (gh.graphql(LINKED_PR_QUERY, {"issueId": issue_node_id}).get("node") or {}).get("timelineItems", {}).get("nodes", [])
    for ev in nodes:
        pr = (ev or {}).get("source") or {}
        if pr and pr.get("state") == "OPEN":
            return pr
    return None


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
