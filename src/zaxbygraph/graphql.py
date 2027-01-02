"""GraphQL bulk source (issue #5): REST listing pages + bulk nested children.

The listing stays on the REST issues endpoint — page by page, one `gh` call
per page — because the issues-list payload defines item identity and the
watermark (a `pullRequests` connection would key items by the pulls id,
which AC8 forbids). What GraphQL removes is the per-item REST fan-out: one
aliased query answers comments/reviews/review-comments/files/pull for a
whole page of items in a single call, and any connection that overflows its
page is flagged so the sync falls back to REST for that item only.

Auth stays `gh api graphql`; nothing but stdlib parses the response. Every
page query also carries `rateLimit { remaining resetAt }` so the source
always knows the last observed budget.
"""
from __future__ import annotations

import json
import subprocess

from zaxbygraph.gh_route import gh_command, gh_environment
from zaxbygraph.github import (
    GitHubError,
    GitHubTransportError,
    GhApiSource,
    _EmptyReadResponse,
    _ReadRetryBudget,
    _response_status,
    _retry_required_read,
    _status_from_stderr,
    _transient_read_status,
    strict_int,
)

#: Numbers per aliased children query (issue + pullRequest aliases each).
GRAPHQL_CHILDREN_PAGE = 40

#: Hard per-request cap on `timelineItems` (GitHub rejects first/last beyond
#: 250 on that connection with EXCESSIVE_PAGINATION — live-verified, #6).
_TIMELINE_PAGE_MAX = 250

#: Continuation page size while draining a flagged timeline (stays well under
#: the per-request cap).
_TIMELINE_CONTINUATION_PAGE = 100

#: Hard ceiling on continuation pages per item: a server that keeps reporting
#: hasNextPage with a non-advancing cursor can never spin the loop forever.
_MAX_CONTINUATION_PAGES = 50

#: Timeline events retained per item. Beyond this the retained set is the
#: contiguous NEWEST 500 (closed events are typically the newest facts), and
#: the sync records the truncation in fetch_log (#6).
_MAX_TIMELINE_EVENTS = 500

#: Sanity bound on the rendered query. The query travels on stdin (issue
#: #23), so Windows' argv limit no longer applies; this only keeps a runaway
#: field set from producing an unbounded request. The binding chunk size is
#: GRAPHQL_CHILDREN_PAGE.
_MAX_QUERY_CHARS = 100_000

#: Numbers per aliased existence probe.
GRAPHQL_DELETED_PAGE = 50

#: Seconds before a hung `gh` subprocess is killed instead of stalling the
#: sync (which holds the whole-run lock) indefinitely.
GH_TIMEOUT_S = 300

_ISSUE_COMMENT_NODES = """
comments(first: 100) {
  totalCount
  pageInfo { hasNextPage }
  nodes {
    databaseId
    body
    createdAt
    updatedAt
    url
    authorAssociation
    author { __typename login url }
  }
}
"""

_FILE_NODES = """
files(first: 100) {
  totalCount
  pageInfo { hasNextPage }
  nodes {
    path
    additions
    deletions
    changeType
  }
}
"""

#: Review comments ride UNDER each review (`Review.comments`); PullRequest
#: has no top-level reviewComments connection, and the draft flag is
#: `isDraft` — both validated against the live schema (issue #5 smoke).
_REVIEW_NODES = """
reviews(first: 50) {
  totalCount
  pageInfo { hasNextPage }
  nodes {
    databaseId
    state
    body
    submittedAt
    url
    author { __typename login }
    comments(first: 100) {
      totalCount
      pageInfo { hasNextPage }
      nodes {
        databaseId
        body
        createdAt
        updatedAt
        url
        authorAssociation
        replyTo { databaseId }
        author { __typename login url }
      }
    }
  }
}
"""

_CLOSING_REFS_NODES = """
closingIssuesReferences(first: 100) {
  totalCount
  pageInfo { hasNextPage }
  nodes {
    number
    repository { nameWithOwner }
  }
}
"""

#: GitHub-reported link selections (issue #27). parent/duplicateOf are
#: SINGULAR nodes (live-schema verified, plan-critic round 1) and may be
#: JSON null (no parent / not a duplicate) — key presence is the carried
#: signal, null is a cleared value.
_LINKED_NODES = """
blockedBy(first: 50) {
  totalCount
  pageInfo { hasNextPage }
  nodes {
    number
    repository { nameWithOwner }
  }
}
"""

_PARENT_NODE = """
parent {
  number
  repository { nameWithOwner }
}
"""

_DUPLICATE_NODE = """
duplicateOf {
  number
  repository { nameWithOwner }
}
"""

_OPEN_PR_NODES = """
closedByPullRequestsReferences(first: 50, includeClosedPrs: false) {
  totalCount
  pageInfo { hasNextPage }
  nodes {
    number
    repository { nameWithOwner }
  }
}
"""

#: Commit messages (issue #27 AC5). The scalar totalCount the v7 selection
#: carried survives inside the node-bearing connection — the probe drop-list
#: keeps the SAME `commits` field name so the fragment tuple and the rendered
#: query cannot drift (plan-critic round 1).
_COMMITS_NODES = """
commits(first: 50) {
  totalCount
  pageInfo { hasNextPage }
  nodes {
    commit {
      oid
      messageHeadline
      messageBody
    }
  }
}
"""

#: Timeline event types the page queries request. REOPENED_EVENT (issue #27
#: AC7) rides the same connection; a host whose schema lacks it is degraded
#: by the capability probe's ENUM introspection (unknown = fail open and
#: include, the #23 rule).
_TIMELINE_EVENT_TYPES = ("CLOSED_EVENT", "CROSS_REFERENCED_EVENT", "REOPENED_EVENT")
_TIMELINE_TYPES_ALL = "[" + ", ".join(_TIMELINE_EVENT_TYPES) + "]"

_TIMELINE_NODES_TMPL = """
timelineItems(first: 50, itemTypes: %(types)s) {
  totalCount
  filteredCount
  pageInfo { hasNextPage endCursor }
  nodes {
    __typename
    ... on ClosedEvent {
      createdAt
      actor { login }
      closer {
        __typename
        ... on Commit { oid }
        ... on PullRequest { number }
      }
    }
    ... on CrossReferencedEvent {
      createdAt
      actor { login }
      isCrossRepository
      willCloseTarget
      source {
        __typename
        ... on Issue { number repository { nameWithOwner } }
        ... on PullRequest { number repository { nameWithOwner } }
      }
    }%(reopened)s
  }
}
"""

_REOPENED_FRAGMENT = """
    ... on ReopenedEvent {
      createdAt
    }
"""


def _timeline_nodes(
    types: str = _TIMELINE_TYPES_ALL, *, omit_filtered_count: bool = False
) -> str:
    """The timelineItems selection at a given itemTypes list. Page queries
    AND continuation queries render through the same helper (the continuation
    path calls GraphQLSource._timeline_selection, which shares this).
    ``omit_filtered_count`` (issue #75/AC22) renders the selection WITHOUT the
    connection's filteredCount for a host whose schema answered a validation
    error naming it - the capability path still filters the rest."""
    reopened = _REOPENED_FRAGMENT if "REOPENED_EVENT" in types else ""
    rendered = _TIMELINE_NODES_TMPL % {"types": types, "reopened": reopened}
    if omit_filtered_count:
        rendered = rendered.replace("\n  filteredCount", "", 1)
    return rendered


#: Timeline events ride every page query (issue #6): closed events carry the
#: closer union (commit sha or pull request number), cross-references carry
#: source/target so direction is stored as carried per side; reopen events
#: (issue #27) land in item_events, never in edges.
_TIMELINE_NODES = _timeline_nodes()

#: Field-selection fragments for the page query, each tagged with the exact
#: schema field it renders; _PULL_TYPE_BLOCKS consumes this tuple. A
#: capability probe drops every fragment whose field the host schema lacks
#: (issue #23, per field).
_PULL_SCALAR_FRAGMENTS = (
    ("additions", "additions"),
    ("deletions", "deletions"),
    ("changedFiles", "changedFiles"),
    ("commits", _COMMITS_NODES),
    ("mergedAt", "mergedAt"),
    ("updatedAt", "updatedAt"),
    ("mergeCommit", "mergeCommit { oid }"),
    ("baseRefName", "baseRefName"),
    ("baseRefOid", "baseRefOid"),
    ("headRefName", "headRefName"),
    ("headRefOid", "headRefOid"),
    ("isDraft", "isDraft"),
    ("mergedBy", "mergedBy { login }"),
)

#: Issue-side selections, tagged with the exact schema field each renders so
#: the capability probe can drop them PER FIELD (issue #23).
_ISSUE_TYPE_BLOCKS = (
    ("comments", _ISSUE_COMMENT_NODES),
    ("blockedBy", _LINKED_NODES),
    ("parent", _PARENT_NODE),
    ("duplicateOf", _DUPLICATE_NODE),
    ("closedByPullRequestsReferences", _OPEN_PR_NODES),
    ("timelineItems", _TIMELINE_NODES),
)

_ISSUE_FIELDS = "\n".join(["databaseId", *(block for _, block in _ISSUE_TYPE_BLOCKS)])

_PULL_TYPE_BLOCKS = (
    ("comments", _ISSUE_COMMENT_NODES),
    *_PULL_SCALAR_FRAGMENTS,
    ("reviews", _REVIEW_NODES),
    ("files", _FILE_NODES),
    ("timelineItems", _TIMELINE_NODES),
    ("closingIssuesReferences", _CLOSING_REFS_NODES),
)

_PULL_FIELDS = "\n".join(["databaseId", *(block for _, block in _PULL_TYPE_BLOCKS)])


def _fields_unfiltered(blocks: tuple, *, omit_filtered_count: bool = False) -> str:
    """The FULL field selection for one type — used when no capability map
    exists or the probe reported nothing for the type (issue #23's fail-open) —
    with the timeline block rendered WITHOUT filteredCount when a host's schema
    answered a validation error naming it (issue #75/AC22): the cached absence
    drives the RENDERING, so every later query omits the field from the start
    instead of failing once per query."""
    out = ["databaseId"]
    for name, block in blocks:
        if name == "timelineItems" and omit_filtered_count:
            out.append(_timeline_nodes(omit_filtered_count=True))
        else:
            out.append(block)
    return "\n".join(out)

#: Field-selection fragments for the page query, each tagged with the exact
#: schema field it renders. A capability probe drops every fragment whose
#: field the host's schema no longer carries — PER FIELD, not per block, so
#: drift on any single selected field degrades that selection instead of
#: aborting the sync with a validation error (issue #23). Omitted names are
#: recorded for fetch_log.
_CHANGE_TYPE_TO_STATUS = {
    "ADDED": "added",
    "DELETED": "removed",
    "MODIFIED": "modified",
    "RENAMED": "renamed",
    "CHANGED": "changed",
    "COPIED": "changed",
}


def _q(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _int_or_none(value) -> int | None:
    """Coerce a scalar from an external JSON payload to int without ever
    raising out of payload mapping (string digits concatenate otherwise).
    A JSON boolean is not a number (issue #53): coercing `true` to 1 would
    fabricate a link to real item #1, so a bool yields None and the caller's
    malformed-node path degrades the connection to union-only."""
    if isinstance(value, bool):
        return None
    if value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None


#: The shape `_link_node` returns for a node it cannot parse (issue #53):
#: a non-dict node or one whose number does not coerce. It flows into the
#: `links` children section, where it is BOTH unparseable at the store layer
#: (`_link_dst` rejects it — defense in depth) and marks the connection for
#: `links_incomplete` here, so a malformed node degrades to union-only
#: instead of presenting a silently cleared/empty connection as complete.
_MALFORMED_LINK_NODE = {"__malformed__": True}


#: Timeline count policy (issue #75): how a carried timeline page's count
#: fields are compared with its rendered node count. On a PULL REQUEST the
#: connection's totalCount IGNORES the itemTypes filter, so it is the
#: COLLECTION's size, not the page's filtered size — comparing it with the
#: node count called every complete PR page unfaithful (the #75 false flag).
#: The FILTERED count is the honest comparator on every kind; totalCount
#: stays the comparator only where it IS the filtered count (issues, and
#: unknown kinds that keep the legacy #53 protection).
def _timeline_count_incomplete(payload: dict) -> bool:
    """True when the count comparison says the page dropped nodes, under
    the ONE timeline count policy shared by `_connection` and
    `_page_rendered_faithfully` (issue #75, plan-critic rounds 1-3):
    filteredCount first (the honest comparator on every kind), the
    totalCount fallback on issue-kind/unknown-kind pages only. The payload
    carries `_rendered` (the rendered node list) and `_kind`."""
    filtered = payload.get("filteredCount")
    rendered = payload.get("_rendered", [])
    kind = payload.get("_kind")
    if isinstance(filtered, int) and not isinstance(filtered, bool):
        return filtered > len(rendered)
    # A host that does not answer filteredCount (or a kind-less caller)
    # keeps the legacy totalCount comparison — never weaken #53 for them.
    if kind != "pr" and isinstance(payload.get("totalCount"), int):
        return bool(payload.get("totalCount")) and payload["totalCount"] > len(rendered)
    return False


def _connection(
    nodes: object, count_policy: object | None = None
) -> tuple[list[dict], bool]:
    """(nodes, incomplete) for one GraphQL connection payload. A null or
    malformed connection value returns ([], False) — callers distinguish a
    genuinely empty page from a section the node did not carry by checking
    key presence before calling this. A malformed CONTAINER inside a carried
    connection (a non-list `nodes`, a non-dict `pageInfo`) or dropped
    non-dict nodes returns ([], True): the section degrades to union-only
    rather than presenting a silently empty page as complete (issue #53).

    A PRESENT, non-null ``totalCount`` that is not a comparable integer
    (bool/str/float) is malformed: the page reads INCOMPLETE (union-only),
    never complete-empty. Base `_connection` excluded bools from the
    comparison entirely (reading a bool or str count as complete — no
    overflow flag), while the timeline count policy flagged ``True > 0``
    through its int comparison; neither path failed closed on a malformed
    value, and any falsely complete carried connection can authorize a
    destructive replacement of stored facts, so every non-comparable count
    now fails closed the way `_page_rendered_faithfully` already does for
    the timeline (issue #53's no-retraction-on-malformed rule; PR #81
    review F-01).

    ``count_policy`` (issue #75) is the ONE count comparison, threaded only
    by the timeline call path; the default keeps the legacy unfiltered
    totalCount behavior for every non-timeline connection (those carry no
    itemTypes filter, so totalCount == the page's own count when fully
    returned)."""
    if not isinstance(nodes, dict):
        return [], False
    raw_nodes = nodes.get("nodes")
    if not isinstance(raw_nodes, list):
        return [], True
    out = [n for n in raw_nodes if isinstance(n, dict)]
    page_info = nodes.get("pageInfo")
    if page_info is None:
        page_info = {}
    elif not isinstance(page_info, dict):
        return [], True
    incomplete = bool(page_info.get("hasNextPage")) or len(out) != len(raw_nodes)
    total = nodes.get("totalCount")
    if count_policy is not None:
        payload = dict(nodes)
        payload["_rendered"] = out
        if count_policy(payload):
            incomplete = True
    elif total is not None and not (
        isinstance(total, int) and not isinstance(total, bool)
    ):
        # Malformed count (bool/str/float): fail closed, union-only.
        incomplete = True
    elif isinstance(total, int) and total > len(out):
        incomplete = True
    return out, incomplete


def _carried_connection(
    raw: object, count_policy: object | None = None
) -> tuple[list[dict], bool]:
    """A CARRIED connection (the caller checked key presence): a non-dict
    value (null, a scalar) is malformed — union-only, never complete-empty
    (issue #53). A dict value goes through `_connection`'s container
    validation. This is the one truth-table entry shared by the link
    connections and the timeline container, so a malformed carried section
    can never present a silently empty page as complete at either site.
    ``count_policy`` (issue #75) is threaded only by the timeline call path."""
    if not isinstance(raw, dict):
        return [], True
    return _connection(raw, count_policy)


def _page_rendered_faithfully(raw: object, *, initial: bool, kind: str | None = None) -> bool:
    """True when a carried timeline page rendered EVERY node it reported.

    A non-dict container, a non-list `nodes`, a non-dict `pageInfo`, or a
    dropped node or an unrecognized type discriminator all mean the retained events are NOT a faithful
    prefix of the page: the events preceding any cursor are partly
    unknowable. Both timeline sites depend on this predicate, because both
    can destroy stored history:

    - the INITIAL page gets no `timeline_cursor`, so `_complete_timeline`
      cannot drain past a prefix it only partly saw;
    - a CONTINUATION page that fails it is treated as unanswerable, so a
      well-formed later page cannot present the accumulated partial set as
      complete.

    `totalCount` is consulted ONLY for the initial page, and only when that
    page also says there is no next page: a page that reports no further
    pages while counting more items than it returned has dropped nodes. On
    a continuation page `totalCount` is the collection's size and legitimately
    exceeds the page's node count, so comparing them there would call every
    legitimate final page unfaithful and truncate a large timeline (the
    regression the re-gate caught). While `hasNextPage` is true the count is
    likewise the collection's, so exceeding the node count is ordinary
    pagination (issue #53, review PRR-004).

    Issue #75 (the unfiltered-count fix): the count comparison now runs
    through the ONE timeline count policy (`_timeline_count_incomplete`),
    threaded by `_children_from_node`'s ``kind`` — on a pull request the
    collection-wide ``totalCount`` no longer flags a complete filtered page
    (``filteredCount`` is the honest comparator), while issue-kind and
    kind-less callers keep the legacy totalCount protection. The malformed
    count arm below (a non-int totalCount on a claimed-last page) is
    unchanged.
    """
    if not isinstance(raw, dict):
        return False
    raw_nodes = raw.get("nodes")
    if not isinstance(raw_nodes, list):
        return False
    page_info = raw.get("pageInfo")
    if not isinstance(page_info, dict):
        return False
    if any(
        not isinstance(node, dict)
        or node.get("__typename") not in ("ClosedEvent", "CrossReferencedEvent", "ReopenedEvent")
        for node in raw_nodes
    ):
        return False
    total = raw.get("totalCount")
    comparable = isinstance(total, int) and not isinstance(total, bool)
    if (
        initial
        and not page_info.get("hasNextPage")
        and "totalCount" in raw
        and total is not None
        and not comparable
    ):
        # A totalCount the store cannot compare (a string, a float, a bool)
        # on a page that claims to be last is not an answer we can check, so
        # the page is not faithful. GitHub emits an int or omits the key;
        # this arm is the malformed-payload contract, not an observed shape.
        # A bool is not an int here, matching `_int_or_none` (PRR-003).
        return False
    if initial and not page_info.get("hasNextPage"):
        payload = dict(raw)
        payload["_rendered"] = raw_nodes
        payload["_kind"] = kind
        if _timeline_count_incomplete(payload):
            return False
    return True


def _commit_message(commit: dict) -> str | None:
    """Headline + body composed into one message string (issue #27 AC5); a
    null messageBody degrades to the headline alone."""
    headline = commit.get("messageHeadline")
    body = commit.get("messageBody")
    if not headline:
        return None
    if body:
        return headline + "\n\n" + body
    return headline


def _comment_payload(node: dict, *, in_reply_to_id=None) -> dict:
    """One comment node -> the REST-shaped dict ingest consumes. When the
    selection carried `authorAssociation` the key is mapped through; when the
    selection lacked it the key stays ABSENT so the store's snapshot fallback
    preserves a REST-native value instead of clearing it (issue #24 AC7)."""
    payload = {
        "id": node.get("databaseId"),
        "body": node.get("body"),
        "user": {
            "login": (node.get("author") or {}).get("login"),
            "html_url": (node.get("author") or {}).get("url"),
            # GitHub's Actor interface has no `type` field; __typename is
            # the discriminator (Bot/User), carried so ingest can set
            # actors.is_bot (issue #67 AC4).
            "type": "Bot" if (node.get("author") or {}).get("__typename") == "Bot" else None,
        },
        "created_at": node.get("createdAt"),
        "updated_at": node.get("updatedAt"),
        "html_url": node.get("url"),
        "in_reply_to_id": in_reply_to_id,
    }
    if "authorAssociation" in node:
        payload["author_association"] = node.get("authorAssociation")
    return payload


def _timeline_event(node: dict) -> dict:
    """One timelineItems node -> the normalized event dict the extract layer
    consumes (transport-agnostic shape; #6). Sub-objects are hardening
    against malformed payloads: an `or {}` guards null, and an isinstance
    guard keeps a non-object JSON value (string/list/number) from raising."""
    typename = node.get("__typename")
    if typename == "ClosedEvent":
        closer = node.get("closer")
        if not isinstance(closer, dict):
            closer = {}
        actor = node.get("actor")
        closer_type = closer.get("__typename")
        return {
            "type": "closed",
            "created_at": node.get("createdAt"),
            "actor_login": actor.get("login")
            if isinstance(actor, dict)
            else None,
            "commit_id": closer.get("oid") if closer_type == "Commit" else None,
            "closer_type": {"Commit": "commit", "PullRequest": "pull_request"}.get(closer_type),
            "closer_number": _int_or_none(closer.get("number"))
            if closer_type == "PullRequest"
            else None,
        }
    if typename == "ReopenedEvent":
        return {
            "type": "reopened",
            "created_at": node.get("createdAt"),
        }
    if typename == "CrossReferencedEvent":
        source = node.get("source")
        if not isinstance(source, dict):
            source = {}
        actor = node.get("actor")
        source_repo = source.get("repository")
        return {
            "type": "cross_referenced",
            "created_at": node.get("createdAt"),
            "actor_login": actor.get("login")
            if isinstance(actor, dict)
            else None,
            "source_typename": source.get("__typename"),
            "source_number": _int_or_none(source.get("number")),
            "source_repo": source_repo.get("nameWithOwner")
            if isinstance(source_repo, dict)
            else None,
            "is_cross_repository": bool(node.get("isCrossRepository")),
        }
    return {"type": str(typename or "unknown").lower()}


def _timeline_selection(
    args: str,
    types: str = _TIMELINE_TYPES_ALL,
    *,
    omit_filtered_count: bool = False,
) -> str:
    """The timelineItems selection shared by the page query and the
    continuation/replacement queries (always inside the 250-per-request
    GitHub cap). `types` is the capability-degraded itemTypes list the source
    computes (issue #27) — page and continuation cannot drift. filteredCount
    rides every rendered timeline selection (issue #75): on a PR the
    connection's totalCount IGNORES itemTypes, so the faithful-page decision
    compares the rendered node count with the FILTERED count. A host whose
    schema lacks the field answers a validation error; the shared retry seam
    (GraphQLSource._graphql) strips it and caches the absence for the run."""
    reopened = (
        " ... on ReopenedEvent { createdAt }" if "REOPENED_EVENT" in types else ""
    )
    return (
        "timelineItems(%s itemTypes: %s) {"
        + (" totalCount" if omit_filtered_count
           else " totalCount filteredCount")
        + " pageInfo { hasNextPage hasPreviousPage startCursor endCursor }"
        " nodes { __typename"
        " ... on ClosedEvent { createdAt actor { login } closer { __typename"
        " ... on Commit { oid } ... on PullRequest { number } } }"
        " ... on CrossReferencedEvent { createdAt actor { login } isCrossRepository"
        " willCloseTarget source { __typename"
        " ... on Issue { number repository { nameWithOwner } }"
        " ... on PullRequest { number repository { nameWithOwner } } } }%s } }"
    ) % (args, types, reopened)


def _strip_filtered_count(query: str) -> str:
    """Remove ONLY the timeline connection's ``filteredCount`` selection
    from a rendered query (issue #75/AC22), in BOTH rendered forms: the
    standalone line the bulk page template emits
    (``\\n  filteredCount\\n``) and the space-separated token the
    continuation/`_timeline_selection` template emits
    (`` totalCount filteredCount pageInfo``). The retry seam is
    deliberately narrow — every other selected field stays, so a host
    lacking only this field keeps answering everything else."""
    query = query.replace(" totalCount filteredCount", " totalCount", 1)
    lines = query.split("\n")
    lines = [ln for ln in lines if ln.strip() != "filteredCount"]
    return "\n".join(lines)


class GraphQLSource(GhApiSource):
    """Default sync source: REST listing pages, GraphQL bulk children."""

    def __init__(self, owner: str, repo: str, gh_bin: str = "gh") -> None:
        super().__init__(owner, repo, gh_bin)
        #: Last budget observed from a page query (None until one succeeds).
        self.rate_limit_remaining: int | None = None
        self.rate_limit_reset_at: str | None = None
        #: Active capability map {"Issue": {fields}, "PullRequest": {fields}}
        #: once a probe ran or a persisted cache was attached (issue #23).
        #: None means "no capability knowledge" - the full field set is sent.
        self._capabilities: dict[str, set[str]] | None = None
        #: Issue #75/AC22: this host's schema answered a validation error
        #: for the timeline connection's filteredCount, so every later
        #: query omits it from the start (the one retry already happened).
        self._filtered_count_unsupported_cached = False
        #: Field names omitted from page queries by the active capabilities,
        #: for sync to record in fetch_log.
        self.omitted_fields: list[str] = []
        #: Section-scoped runtime errors dropped by the last chunk query,
        #: {number: [(section, error-type, message-head), ...]} (issue #23).
        self.last_fetch_drops: dict[int, list[tuple[str, str, str]]] = {}

    # -- capability probe ---------------------------------------------------

    def probe_capabilities(self) -> dict[str, set[str]]:
        """Introspect the Issue/PullRequest field sets once and ACTIVATE the
        result for query building on this source (issue #23).

        A second call costs no introspection. The page-query builder consults
        the active map and omits absent fields; sync persists the map in the
        `meta` table keyed by host and gh version and re-attaches it with
        attach_capabilities on later runs. A probe failure propagates to the
        caller, which fails open (sync proceeds with the full field set)."""
        if self._capabilities is not None:
            return self._capabilities
        # GitHub caps each introspection field at TWO uses per query, so the
        # probe splits across queries — at most two __type/fields selections
        # and one enumValues per query — and the merged result is what gets
        # cached (issue #65 AC9: the single stacked query was rejected on
        # every sync, silently disabling the #23 schema-drift protection).
        queries = (
            "query { rateLimit { remaining resetAt } "
            'i: __type(name: "Issue") { fields(includeDeprecated: true) { name } } '
            'p: __type(name: "PullRequest") { fields(includeDeprecated: true) { name } } }',
            'query { ic: __type(name: "IssueComment") { fields(includeDeprecated: true) { name } } '
            'rc: __type(name: "PullRequestReviewComment") '
            "{ fields(includeDeprecated: true) { name } } }",
            'query { t: __type(name: "IssueTimelineItemsItemType") '
            "{ enumValues { name } } }",
        )
        payload: dict = {}
        for query in queries:
            part = self._graphql(query)
            if isinstance(part, dict):
                payload.update(part)
        caps: dict[str, set[str]] = {}
        for alias, type_name in (
            ("i", "Issue"),
            ("p", "PullRequest"),
            ("ic", "IssueComment"),
            ("rc", "PullRequestReviewComment"),
        ):
            node = payload.get(alias)
            names: set[str] = set()
            if isinstance(node, dict) and isinstance(node.get("fields"), list):
                names = {
                    str(f.get("name"))
                    for f in node["fields"]
                    if isinstance(f, dict) and f.get("name")
                }
            if names:
                # An empty introspection answer means "unknown", not "the type
                # has no fields" — omit it so the fail-open rule applies.
                caps[type_name] = names
        enum_node = payload.get("t")
        enum_names: set[str] = set()
        if isinstance(enum_node, dict) and isinstance(enum_node.get("enumValues"), list):
            enum_names = {
                str(v.get("name"))
                for v in enum_node["enumValues"]
                if isinstance(v, dict) and v.get("name")
            }
        if enum_names:
            # Stored ONLY when introspection answered (issue #27): a null or
            # absent value never reaches the persistence serializer (round-2
            # critic probe: sorted(None) aborts sync); an absent key on
            # re-attach means unknown, which fails open.
            caps["timeline_event_types"] = enum_names
        self._capabilities = caps
        return caps

    def attach_capabilities(self, caps: dict) -> None:
        """Activate a PERSISTED capability map (never introspects).

        Accepts the JSON round-trip shape {"Issue": [...], "PullRequest":
        [...], "IssueComment": [...], "PullRequestReviewComment": [...]};
        malformed or EMPTY entries are ignored — an empty field set
        means "unknown", never "the type has no fields", so a corrupt meta
        row degrades to no-capabilities (full field set) rather than
        stripping the query down to databaseId alone."""
        parsed: dict[str, set[str]] = {}
        for type_name in ("Issue", "PullRequest", "IssueComment", "PullRequestReviewComment", "timeline_event_types"):
            fields = caps.get(type_name) if isinstance(caps, dict) else None
            # The probe path passes sets, the meta-cache path passes lists
            # (JSON round-trip): accept any non-string collection, but every
            # entry must be a real field name — a corrupt row degrades to
            # "unknown" (full field set), never to a stripped query.
            if isinstance(fields, (list, set, tuple, frozenset)) and len(fields) > 0:
                names = {f for f in fields if isinstance(f, str) and f}
                if names:
                    parsed[type_name] = names
        self._capabilities = parsed or None

    def _timeline_item_types(self) -> str:
        """The itemTypes list the page/continuation queries request, degraded
        when the probe's ENUM introspection knows the host schema lacks
        REOPENED_EVENT (issue #27). Unknown (no probe, empty answer) fails
        open to the full list; the two baseline event types are never
        dropped."""
        event_types = (
            self._capabilities.get("timeline_event_types")
            if self._capabilities
            else None
        )
        if event_types is None:
            return _TIMELINE_TYPES_ALL
        kept = [t for t in _TIMELINE_EVENT_TYPES if t in event_types]
        if not kept:
            kept = ["CLOSED_EVENT", "CROSS_REFERENCED_EVENT"]
        return "[" + ", ".join(kept) + "]"

    def _timeline_block(self, *, omit_filtered_count: bool = False) -> str:
        return _timeline_nodes(
            self._timeline_item_types(), omit_filtered_count=omit_filtered_count
        )

    def _fields_for(self, kind: str) -> str:
        """Field selection for one alias, honoring the active capability map.

        Without capabilities the full historical field set is rendered. With
        them, every block whose lead field the schema lacks is dropped and
        its name recorded in omitted_fields. Comment-scope fields
        (authorAssociation, issue #24) are gated per COMMENT type: a probe
        that knows the comment type and lacks the field strips the line from
        the comment blocks; an unknown comment type fails open."""
        if kind == "pr":
            blocks = _PULL_TYPE_BLOCKS
        else:
            blocks = _ISSUE_TYPE_BLOCKS
        # Issue #75/AC22: a host whose schema lacks the timeline connection's
        # filteredCount (learned through the validation-error retry) has the
        # field omitted from the RENDERED selection from the start — the cache
        # drives rendering, not just retry suppression. It rides the existing
        # capability-aware path: every other known omission still applies.
        omit_fc = self._filtered_count_unsupported_cached
        caps = self._capabilities
        if caps is None:
            return _fields_unfiltered(blocks, omit_filtered_count=omit_fc)
        present = caps.get("PullRequest" if kind == "pr" else "Issue")
        if present is None:
            # The probe reported nothing for this type: unknown, not absent —
            # fail open to the full selection (issue #23).
            return _fields_unfiltered(blocks, omit_filtered_count=omit_fc)
        issue_comment_caps = caps.get("IssueComment")
        strip_issue = (
            issue_comment_caps is not None
            and "authorAssociation" not in issue_comment_caps
        )
        review_comment_caps = caps.get("PullRequestReviewComment")
        strip_review = (
            review_comment_caps is not None
            and "authorAssociation" not in review_comment_caps
        )
        parts = ["databaseId"]
        timeline_block = self._timeline_block(omit_filtered_count=omit_fc)
        for field, block in blocks:
            if block is _TIMELINE_NODES:
                block = timeline_block
            if field in present:
                if strip_issue and block is _ISSUE_COMMENT_NODES:
                    block = block.replace("    authorAssociation\n", "")
                    # Record the sub-block drop like #23 records block drops
                    # (deduped): otherwise a host-side authorAssociation drop
                    # is the one capability drop status coverage can never
                    # see (issue #24 implementation review).
                    if "authorAssociation" not in self.omitted_fields:
                        self.omitted_fields.append("authorAssociation")
                elif strip_review and block is _REVIEW_NODES:
                    block = block.replace("        authorAssociation\n", "")
                    if "authorAssociation" not in self.omitted_fields:
                        self.omitted_fields.append("authorAssociation")
                parts.append(block)
            else:
                self.omitted_fields.append(field)
        return "\n".join(parts)

    # -- transport ----------------------------------------------------------

    def _filtered_count_unsupported(
        self, hard: list[dict], query: str
    ) -> bool:
        """True when a GraphQL validation failure names the timeline
        connection's filteredCount (issue #75/AC22) AND this query still
        selects it AND the absence is not already cached."""
        if self._filtered_count_unsupported_cached:
            return False
        if "filteredCount" not in query:
            return False
        for e in hard:
            if not isinstance(e, dict):
                continue
            message = str(e.get("message", ""))
            if "filteredCount" in message and (
                "doesn't exist" in message or "Cannot query field" in message
            ):
                return True
        return False

    @staticmethod
    def _errors_body(stdout: str | None) -> list[dict]:
        """The dict entries of a GraphQL ``errors`` body written to stdout,
        or [] when stdout is not such a body. gh exits non-zero for ANY
        errored response, so the zero-exit path's error handling never sees
        these bodies; the AC22 seam (issue #75) parses one here so a host
        whose schema lacks the timeline connection's filteredCount gets its
        ONE stripped retry instead of a fatal error."""
        if not stdout:
            return []
        try:
            data = json.loads(stdout.strip() or "{}")
        except (ValueError, RecursionError):
            # PR #83 review (F-B1), composed (issue #82's 05-fix-plan.md): a
            # pathologically nested untrusted body raises RecursionError, not
            # a ValueError; EVERY stdout parse site of THIS GRAPHQL TRANSPORT
            # (the seam's _errors_body, _errors_payload, and the zero-exit
            # json.loads) catches the same tuple so both exit paths fail
            # closed the SAME way. The REST transport's parse sites live in
            # github.py and are tracked separately (PR #81 review F-04
            # follow-up question).
            return []
        if not isinstance(data, dict):
            return []
        errors = data.get("errors")
        if not isinstance(errors, list):
            return []
        return [e for e in errors if isinstance(e, dict)]

    @staticmethod
    def _errors_payload(stdout: str | None) -> dict | None:
        """The full GraphQL response dict of a non-zero exit's stdout, or None
        when stdout is not such a body (issue #82): gh exits non-zero for ANY
        errored response, writing the errors body to stdout with a one-line
        gh: diagnostic on stderr, so this ONE parse feeds the classification,
        the data-dict soft-success gate, and the shared return tail. On the
        combined PR #81 tree its seam's list-returning _errors_body slots in
        before classification per the approved composition rule (issue #82's
        05-fix-plan.md)."""
        if not stdout:
            return None
        try:
            parsed = json.loads(stdout.strip() or "{}")
        except (ValueError, RecursionError):
            # PR #83 review (F-B1): a pathologically nested untrusted body
            # raises RecursionError, which is not a ValueError; both parse
            # sites catch it together so the two exit paths fail closed the
            # SAME way (the critic's probe verified the escape at both).
            return None
        if not isinstance(parsed, dict):
            return None
        return parsed

    def _classify_errors(
        self, errors: list, aliases: dict[str, int] | None
    ) -> tuple[list[dict], dict[int, list[tuple[str, str, str]]]]:
        """The ONE GraphQL errors-body classification (issue #82): shared by
        the zero-exit path (which parses its body first) and the non-zero path
        (which parses stdout before reaching it). NOT_FOUND on an issue/pull
        reference -> soft (per-item REST fallback); RATE_LIMIT -> hard (the
        sleep/retry ladder must see it, PR #37 review); an error scoped by
        path to a known alias's section -> dropped (the absent-section REST
        fallback answers it); everything else -> hard. Returns
        (hard, dropped)."""
        hard: list[dict] = []
        dropped: dict[int, list[tuple[str, str, str]]] = {}
        for e in errors:
            if not isinstance(e, dict):
                continue
            etype = str(e.get("type", "")).upper()
            emsg = str(e.get("message", ""))
            if (
                etype == "NOT_FOUND"
                or "Could not resolve to an issue" in emsg
                or "Could not resolve to a pullRequest" in emsg
            ):
                continue
            if "RATE_LIMIT" in etype or "rate limit" in emsg.lower():
                # A rate-limit error must always surface to the sleep/retry
                # ladder, even when GitHub scopes it to one section with a
                # path - dropping it would store partial data as a clean
                # run and keep hammering a throttled API (PR #37 review).
                hard.append(e)
                continue
            path = e.get("path")
            if (
                aliases is not None
                and isinstance(path, list)
                and len(path) >= 3
                and path[0] == "repository"
                and isinstance(path[1], str)
                and path[1] in aliases
                and isinstance(path[2], str)
            ):
                number = aliases[path[1]]
                dropped.setdefault(number, []).append(
                    (path[2], etype or "GRAPHQL_ERROR", emsg[:120])
                )
                continue
            hard.append(e)
        return hard, dropped

    def _graphql(
        self, query: str, aliases: dict[str, int] | None = None, *, stripped: bool = False
    ) -> dict:
        """One GraphQL request. The query travels on stdin as the JSON
        request body (`gh api graphql --input -`, issue #23): no argv element
        carries query text, so Windows' CreateProcessW command-line limit can
        never truncate a page query again.

        `aliases` maps this query's item aliases to their numbers; errors
        whose path scopes them to one alias's section
        (["repository", <alias>, <section>, ...]) are then DROPPED rather
        than raised - the section key is removed from that item's node so the
        sync's per-item REST fallback answers it, and the drop is recorded on
        last_fetch_drops for fetch_log. Validation errors (data null) and
        anything not scoped to a known alias stay hard."""
        self.last_dropped_sections: dict[int, list[tuple[str, str, str]]] = {}
        cmd = gh_command([self.gh_bin, "api", "graphql", "--input", "-"])
        try:
            proc = subprocess.run(
                cmd,
                check=False,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                input=json.dumps({"query": query}),
                env=gh_environment(),
                timeout=GH_TIMEOUT_S,
            )
        except FileNotFoundError as exc:
            # Typed (issue #65 AC3): a subprocess that could not be launched
            # or did not answer in time is a TRANSPORT failure, so a GraphQL
            # children query over it degrades to the per-item REST path.
            raise GitHubTransportError(
                "gh CLI not found. Install GitHub CLI and authenticate with gh auth login."
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise GitHubTransportError(
                f"gh api graphql timed out after {GH_TIMEOUT_S}s"
            ) from exc
        except OSError as exc:
            # Every OTHER launch failure (PermissionError, WinError 193 on
            # a non-executable file, ENOEXEC) is still a TRANSPORT failure
            # (PR #76 review PRR-021): the typed class is what carries it
            # into the REST degradation ladder; a raw OSError bypasses
            # GitHubError entirely. FileNotFoundError above keeps its
            # specific message.
            raise GitHubTransportError(
                f"gh CLI could not be launched: {exc}"
            ) from exc
        stdout = proc.stdout.strip()
        if not stdout and (proc.returncode == 0 or not proc.stderr.strip()):
            raise _EmptyReadResponse("gh api graphql returned no response body")
        nonzero_err: str | None = None
        if proc.returncode != 0:
            nonzero_err = (proc.stderr or proc.stdout or "gh api graphql failed").strip()
            # Issue #82: gh exits NON-ZERO for ANY errored response (errors
            # body on stdout, a one-line gh: diagnostic on stderr), so the
            # classification below is what every errored response hits in
            # production. Unified ordering (plan-critic-approved): parse the
            # body, CLASSIFY the errors regardless of `data`, raise with the
            # stderr-derived message and stdout-derived 429 priority, and let
            # the data-dict gate decide SOFT success only.
            data = self._errors_payload(proc.stdout) or {}
        else:
            try:
                data = json.loads(stdout)
            except (ValueError, RecursionError) as exc:
                # PR #83 review (F-B1): a pathologically nested untrusted body
                # raises RecursionError, which is not a ValueError; both parse
                # sites catch it together so the two exit paths fail closed
                # the SAME way (critic-probe verified at head and base).
                raise GitHubError(f"unexpected graphql payload: {exc}") from exc
            if not isinstance(data, dict):
                raise GitHubError("unexpected graphql payload")
        # Issue #75/AC22 seam, slotted before classification per the approved
        # composition rule (issue #82's 05-fix-plan.md): gh exits NON-ZERO for
        # ANY errored response, so a host whose schema lacks the timeline
        # connection's filteredCount surfaces its data:null validation error
        # HERE, never through the zero-exit path in production. Parse the body
        # as the flat errors list and retry this query ONCE with only
        # filteredCount stripped, caching the absence so every later query
        # (bulk and continuation) omits it from the start. Narrow by
        # construction — every other error keeps its classification below.
        seam_hard = self._errors_body(proc.stdout)
        if seam_hard and not stripped and self._filtered_count_unsupported(seam_hard, query):
            self._filtered_count_unsupported_cached = True
            return self._graphql(
                _strip_filtered_count(query), aliases, stripped=True
            )
        errors = data.get("errors")
        if errors or nonzero_err is not None:
            error_list = errors if isinstance(errors, list) else []
            # A mixed payload (one alias NOT_FOUND next to a RATE_LIMITED)
            # must surface the rate-limit error so sync's sleep-retry sees it.
            # The selection feeds only the ZERO-exit fatal raise (the non-zero
            # path raises with the stderr-derived message below), so it is
            # computed only there (PR review r3 nit).
            if nonzero_err is None:
                first = next(
                    (
                        e
                        for e in error_list
                        if isinstance(e, dict)
                        and (
                            "RATE_LIMIT" in str(e.get("type", "")).upper()
                            or "rate limit" in str(e.get("message", "")).lower()
                        )
                    ),
                    error_list[0] if error_list else {},
                )
                message = str(first.get("message") or "graphql error") if isinstance(first, dict) else "graphql error"
                type_name = str(first.get("type", "")).upper() if isinstance(first, dict) else ""
                status = 429 if ("RATE_LIMIT" in type_name or "rate limit" in message.lower()) else None
            # Per-alias NOT_FOUND errors ride alongside partial data when an
            # item was deleted between the listing and this query; the nulled
            # aliases then degrade to the per-item REST path below instead of
            # aborting the whole run. A runtime per-field error scoped to one
            # alias's section (FORBIDDEN on a connection, issue #23) likewise
            # only drops that section: the errored key is removed from the
            # item's node so the established absent-section REST fallback
            # answers it. Validation errors (data null) and anything not
            # scoped to a known alias fail closed.
            hard, dropped = self._classify_errors(error_list, aliases)
            self.last_dropped_sections = dropped
            # Issue #82 (PR review r1/r2): a NON-ZERO exit means gh judged the
            # response errored, so soft success additionally requires EVERY
            # reported error to be classifiable and soft. A non-zero body with
            # a data dict but NO errors (a non-list or empty errors field), or
            # whose errors list carries entries the classifier must SKIP
            # (non-dict elements), is an UNCLASSIFIED failure, never a
            # success; the zero-exit path keeps its existing skip-and-continue
            # behavior for malformed entries.
            malformed = sum(1 for e in error_list if not isinstance(e, dict))
            unclassified = not error_list or malformed
            if (
                hard
                or (nonzero_err is not None and unclassified)
                or not isinstance(data.get("data"), dict)
            ):
                if nonzero_err is not None:
                    # Issue #82: the non-zero path keeps the stderr-derived
                    # message text, and derives the STATUS from the classified
                    # errors: a rate-limit-shaped hard error surfaces as 429 so
                    # sync's sleep/retry ladder sees it regardless of stderr
                    # wording (plan-critic r1); everything else keeps
                    # _status_from_stderr's stderr-derived class.
                    rate_limited = any(
                        "RATE_LIMIT" in str(e.get("type", "")).upper()
                        or "rate limit" in str(e.get("message", "")).lower()
                        for e in hard
                    )
                    status = 429 if rate_limited else _status_from_stderr(nonzero_err)
                    raise self._with_rate_budget(
                        GitHubError(
                            nonzero_err, status=status,
                            response_status=_response_status(nonzero_err),
                        )
                    )
                raise self._with_rate_budget(GitHubError(message, status=status))
        payload = data.get("data")
        if not isinstance(payload, dict):
            raise GitHubError("unexpected graphql payload")
        budget = payload.get("rateLimit")
        if isinstance(budget, dict):
            remaining = budget.get("remaining")
            reset_at = budget.get("resetAt")
            if isinstance(remaining, int):
                self.rate_limit_remaining = remaining
            if isinstance(reset_at, str):
                self.rate_limit_reset_at = reset_at
        return payload

    # -- bulk children ------------------------------------------------------

    def fetch_children(self, items: list[dict]) -> dict[int, dict]:
        """Nested children for a listing page, one query per size-bounded
        chunk (issue #5; Windows argv limit per the PR-13 review).

        Returns {number: children}. Children carry REST-shaped
        issue_comments / review_comments / reviews / files / pull, plus the
        item's normalized timeline events (#6). A comments/reviews/files
        connection that overflowed its first page adds a `<name>_incomplete`
        flag so the sync finishes it over REST for that item only;
        `timeline_incomplete` is different — GraphQL-only, never finished
        over REST — so fetch_children drains it itself (bounded; at the cap
        the retained set is the contiguous newest events and the flag stays
        set for sync to record in fetch_log). Items whose node did not
        resolve are omitted (the sync then uses the per-item REST path for
        them)."""
        children: dict[int, dict] = {}
        kinds: dict[int, str] = {}
        chunk: list[dict] = []
        self.last_fetch_drops = {}
        for raw in items:
            if isinstance(raw, dict) and "number" in raw:
                number = strict_int(raw["number"])
                if number is not None:
                    # A boolean/float number is not another item's number
                    # (review finding G1); sync records it as malformed.
                    kinds[number] = "pr" if "pull_request" in raw else "issue"
            chunk.append(raw)
            if len(chunk) >= GRAPHQL_CHILDREN_PAGE or self._chunk_query_len(chunk) >= _MAX_QUERY_CHARS:
                children.update(self._fetch_required_chunk(chunk))
                chunk = []
        if chunk:
            children.update(self._fetch_required_chunk(chunk))
        for number in sorted(kinds):
            child = children.get(number)
            if child is not None and child.get("timeline_incomplete"):
                self._complete_timeline(number, kinds[number], child)
        return children

    def _fetch_required_chunk(self, chunk: list[dict]) -> dict[int, dict]:
        """Retry a chunk and split it once after two gateway timeouts."""
        budget = _ReadRetryBudget()
        consecutive_timeouts = 0
        while True:
            try:
                return self._fetch_children_chunk(chunk)
            except GitHubError as exc:
                status = _transient_read_status(exc)
                if not budget.wait(exc):
                    raise
                consecutive_timeouts = (
                    consecutive_timeouts + 1 if status in (502, 504) else 0
                )
                if consecutive_timeouts == 2 and len(chunk) > 1:
                    break

        middle = len(chunk) // 2
        # Each half gets a single extra wait and cannot split again.
        left = _retry_required_read(self._fetch_children_chunk, chunk[:middle], delays=(1,))
        right = _retry_required_read(self._fetch_children_chunk, chunk[middle:], delays=(1,))
        return left | right

    def _timeline_page(self, number: int, kind: str, args: str) -> tuple[list[dict], dict]:
        """One timeline page for a single item: (events, pageInfo). `args`
        carries the caller's pagination clause (first/last/after/before) —
        every call site keeps its page size at or under _TIMELINE_PAGE_MAX,
        the GitHub per-request cap."""
        alias = ("p" if kind == "pr" else "i") + str(number)
        node_name = "pullRequest" if kind == "pr" else "issue"
        query = (
            "query { rateLimit { remaining resetAt } "
            f"repository(owner: {_q(self.owner)}, name: {_q(self.repo)}) {{ "
            f"{alias}: {node_name}(number: {number}) {{ "
            f"{_timeline_selection(args, self._timeline_item_types(), omit_filtered_count=self._filtered_count_unsupported_cached)} }} }} }}"
        )
        # The alias map lets a section-scoped runtime error degrade the same
        # way the page query degrades: the timeline section drops and the
        # retained-set/truncation flag rules apply, instead of aborting the
        # whole sync (issue #23 review round 2).
        payload = _retry_required_read(self._graphql, query, {alias: number})
        repo_payload = payload.get("repository")
        if not isinstance(repo_payload, dict):
            raise GitHubError("unexpected graphql repository payload")
        node = repo_payload.get(alias)
        if not isinstance(node, dict):
            return [], {}
        connection = node.get("timelineItems")
        if not isinstance(connection, dict):
            return [], {}
        if not _page_rendered_faithfully(connection, initial=False):
            # The page did not render every node it reported (a dropped
            # non-dict node, or a malformed container). The retained events
            # are not a faithful prefix, so the drain must not treat them as
            # an answer: report the page as unanswerable and keep the
            # truncation flag set — the PRR-004 contract applied to the
            # continuation (issue #53). `totalCount` is NOT consulted here:
            # on a continuation page it is the collection's size, so a
            # legitimate final page would be called unfaithful and a large
            # timeline truncated.
            return [], {}
        events, _ = _connection(connection)
        page_info = connection.get("pageInfo")
        if not isinstance(page_info, dict):
            # Malformed continuation metadata is unanswerable, not "no more
            # pages": returning it raw made _complete_timeline read
            # hasNextPage=False and clear the truncation flag (issue #53,
            # review PRR-004). An unanswerable page keeps the flag set.
            return [], {}
        return [_timeline_event(e) for e in events], page_info

    def _complete_timeline(self, number: int, kind: str, child: dict) -> None:
        """Finish a flagged timeline and own the `timeline_incomplete` flag.

        The flag is CLEARED only when a continuation page explicitly reported
        `hasNextPage: false` AND the accumulated set is within
        _MAX_TIMELINE_EVENTS — a genuinely drained, genuinely small timeline
        is complete, not truncated. Every degenerate outcome keeps the flag
        set so sync records the truncation in fetch_log rather than silently
        presenting a partial timeline as complete:

        - the cap trips with pages still remaining (the retained set becomes
          the contiguous NEWEST _MAX_TIMELINE_EVENTS events via two chained
          `last:` pages walking back through the newest page's startCursor);
        - the accumulated set overshoots the cap because the last continuation
          page straddled it (same newest-window replacement);
        - a page is unanswerable (null endCursor with hasNextPage, a missing
          or null alias mid-drain) or the cursor stops advancing — the
          partial set is kept and the flag stays set.
        """
        events = list(child.get("timeline") or [])
        cursor = child.get("timeline_cursor")
        last_page_saw_more: bool | None = None
        pages = 0
        while (
            cursor
            and len(events) < _MAX_TIMELINE_EVENTS
            and pages < _MAX_CONTINUATION_PAGES
        ):
            page, info = self._timeline_page(
                number,
                kind,
                f"first: {_TIMELINE_CONTINUATION_PAGE} after: {_q(cursor)}",
            )
            pages += 1
            if not page and not info:
                # Unanswerable page (missing/null alias): we cannot know
                # whether more events exist, so keep the flag set.
                child["timeline"] = events
                child.pop("timeline_cursor", None)
                return
            events.extend(page)
            last_page_saw_more = bool(info.get("hasNextPage"))
            new_cursor = info.get("endCursor")
            if last_page_saw_more and new_cursor and new_cursor != cursor:
                cursor = new_cursor
            else:
                cursor = None
                if last_page_saw_more:
                    # hasNextPage true but the cursor is missing or did not
                    # advance: undrillable, keep the flag set.
                    child["timeline"] = events
                    child.pop("timeline_cursor", None)
                    return
        drained = last_page_saw_more is False and len(events) <= _MAX_TIMELINE_EVENTS
        if drained:
            child["timeline"] = events
            child.pop("timeline_incomplete", None)
        else:
            newest, info = self._timeline_page(number, kind, f"last: {_TIMELINE_PAGE_MAX}")
            if not newest and not info:
                # The replacement page is unanswerable (a missing alias, or a
                # page that did not render faithfully) — NOT an empty
                # collection. Keep the retained set and the flag rather than
                # erasing the events we do have: `([], {})` from
                # `_timeline_page` is ambiguous, and only the retained set is
                # known to be real (issue #53, review PRR-004).
                child["timeline"] = events
                child.pop("timeline_cursor", None)
                return
            if info.get("hasPreviousPage") and info.get("startCursor"):
                older, _ = self._timeline_page(
                    number,
                    kind,
                    f"last: {_TIMELINE_PAGE_MAX} before: {_q(info['startCursor'])}",
                )
                newest = older + newest
            child["timeline"] = newest
        child.pop("timeline_cursor", None)

    def _chunk_query_len(self, chunk: list[dict]) -> int:
        """Rendered length of the query the chunk would produce (upper
        bound: counts every alias at its full field-set size)."""
        total = 120  # envelope + owner/repo + rateLimit selection
        for raw in chunk:
            if not isinstance(raw, dict) or "number" not in raw:
                continue
            fields = _PULL_FIELDS if "pull_request" in raw else _ISSUE_FIELDS
            total += len(fields) + 80
        return total

    def _fetch_children_chunk(self, chunk: list[dict]) -> dict[int, dict]:
        aliases: list[str] = []
        wanted: list[tuple[int, str, str]] = []
        alias_numbers: dict[str, int] = {}
        for raw in chunk:
            if not isinstance(raw, dict) or "number" not in raw:
                continue
            number = strict_int(raw["number"])
            if number is None:
                # Issue #88 AC4: one malformed row must never abort the whole
                # chunk; the sync layer records the skip and pins the
                # recovery floor (the per-item branch owns the record). A
                # boolean/float is malformed too (review finding G1).
                continue
            kind = "pr" if "pull_request" in raw else "issue"
            alias = ("p" if kind == "pr" else "i") + str(number)
            fields = self._fields_for(kind)
            aliases.append(f"{alias}: {'pullRequest' if kind == 'pr' else 'issue'}(number: {number}) {{{fields}}}")
            wanted.append((number, alias, kind))
            alias_numbers[alias] = number
        if not aliases:
            return {}
        query = (
            "query { rateLimit { remaining resetAt } "
            f"repository(owner: {_q(self.owner)}, name: {_q(self.repo)}) {{ "
            + " ".join(aliases) + " } }"
        )
        payload = self._graphql(query, aliases=alias_numbers)
        repo = payload.get("repository")
        if not isinstance(repo, dict):
            raise GitHubError("unexpected graphql repository payload")
        for number, drops in self.last_dropped_sections.items():
            self.last_fetch_drops.setdefault(number, []).extend(drops)
        out: dict[int, dict] = {}
        for number, alias, kind in wanted:
            node = repo.get(alias)
            if not isinstance(node, dict):
                continue
            for section, _, _ in self.last_dropped_sections.get(number, []):
                # The errored section must read as ABSENT (not empty) so the
                # sync's per-item REST fallback answers it (issue #23).
                node.pop(section, None)
            out[number] = self._children_from_node(node, kind=kind)
        return out

    def _children_from_node(self, node: dict, *, kind: str | None = None) -> dict:
        """Nested children for one node. ``kind`` is the item kind
        ("pr"/"issue") when the caller knows it (issue #75): the timeline
        count policy needs it because a PR's timelineItems.totalCount is
        the COLLECTION's size. Production threads it from the chunk
        builder's per-kind fields choice; a kind-less direct caller keeps
        the legacy totalCount protection (the #53 rule)."""
        children: dict = {}
        # A section the node does not carry (permission mask, partial error)
        # must stay ABSENT so the sync's per-item REST fallback runs for it;
        # writing [] would present a silently empty page as complete.
        if node.get("comments") is not None:
            comments, comments_more = _carried_connection(node.get("comments"))
            children["issue_comments"] = [_comment_payload(c) for c in comments]
            if comments_more:
                children["issue_comments_incomplete"] = True

        if node.get("reviews") is not None:
            reviews, reviews_more = _carried_connection(node.get("reviews"))
            review_nodes = [r for r in reviews]
            children["reviews"] = [
                {
                    "id": r.get("databaseId"),
                    "state": r.get("state"),
                    "body": r.get("body"),
                    "user": {
                        "login": (r.get("author") or {}).get("login"),
                        "type": "Bot" if (r.get("author") or {}).get("__typename") == "Bot" else None,
                    },
                    "submitted_at": r.get("submittedAt"),
                    "html_url": r.get("url"),
                }
                for r in review_nodes
            ]
            if reviews_more:
                children["reviews_incomplete"] = True

            review_payloads = [_carried_connection(r.get("comments")) for r in review_nodes]
            review_comments = [c for payload, _ in review_payloads for c in payload]
            children["review_comments"] = [
                _comment_payload(
                    c, in_reply_to_id=(c.get("replyTo") or {}).get("databaseId")
                )
                for c in review_comments
            ]
            # Reviews beyond the first page never had their comments
            # requested, so their review comments are incomplete too.
            rc_more = reviews_more or any(more for _, more in review_payloads)
            if rc_more:
                children["review_comments_incomplete"] = True

        if node.get("files") is not None:
            files, files_more = _carried_connection(node.get("files"))
            children["files"] = [
                {
                    "filename": f.get("path"),
                    "status": _CHANGE_TYPE_TO_STATUS.get(f.get("changeType"), "changed"),
                    **({"_change_type_unknown": True} if f.get("changeType") not in _CHANGE_TYPE_TO_STATUS else {}),
                    "additions": _int_or_none(f.get("additions")),
                    "deletions": _int_or_none(f.get("deletions")),
                    "changes": (
                        None
                        if _int_or_none(f.get("additions")) is None
                        or _int_or_none(f.get("deletions")) is None
                        else _int_or_none(f.get("additions"))
                        + _int_or_none(f.get("deletions"))
                    ),
                    "sha": None,
                }
                for f in files
            ]
            if files_more:
                children["files_incomplete"] = True

        if node.get("baseRefName") is not None or node.get("mergedAt") is not None:
            # The pull section is gated on its OWN fields, not on `files`:
            # a node whose files connection is masked must not silently lose
            # mergedBy / closingIssuesReferences (issue #6 review round 2).
            # Presence alone is not enough: a permission-masked field comes
            # back null WITH the key present, and treating it as complete
            # would present an unanswered pull as real (issue #23).
            merge_commit = node.get("mergeCommit") or {}
            merged_by = node.get("mergedBy")
            merged_by_login = (
                merged_by.get("login") if isinstance(merged_by, dict) else None
            )
            # Key PRESENCE first (cubic PR #54 round 1): a capability mask
            # leaves the field out of the node entirely, and
            # `_carried_connection(None)` reports a malformed carried
            # section — so every affected PR logged a false "closing
            # references truncated". An absent field is unanswered, not
            # truncated; a field present with null IS malformed (the
            # carried-connection truth table).
            if "closingIssuesReferences" in node:
                closing_refs, closing_more = _carried_connection(
                    node.get("closingIssuesReferences")
                )
            else:
                closing_refs, closing_more = [], False
            pull_payload = {
                "additions": node.get("additions"),
                "deletions": node.get("deletions"),
                "changed_files": node.get("changedFiles"),
                "commits": (node.get("commits") or {}).get("totalCount"),
                "merged_at": node.get("mergedAt"),
                "updated_at": node.get("updatedAt"),
                "merge_commit_sha": merge_commit.get("oid"),
                "base": {"ref": node.get("baseRefName")},
                "head": {"ref": node.get("headRefName")},
                "draft": bool(node.get("isDraft")),
                "merged_by": merged_by_login,
                "closing_issues_references": [
                    {
                        "number": _int_or_none(ref.get("number")),
                        "repo": (ref.get("repository") or {}).get("nameWithOwner"),
                    }
                    for ref in closing_refs
                ],
            }
            for side in ("base", "head"):
                oid_field = f"{side}RefOid"
                if oid_field in node:
                    pull_payload[side]["sha"] = node[oid_field]
            # Presence-preserving emission (issue #24): the pull-owned
            # ABSENT-merge columns must only see a key the node actually
            # carried. A capability-masked selection leaves the field out of
            # the node; emitting the REST key with null here would convert
            # "unknown" into explicit-null clearing of a stored value.
            for graphql_field, rest_key in (
                ("mergedAt", "merged_at"),
                ("updatedAt", "updated_at"),
                ("mergeCommit", "merge_commit_sha"),
                ("mergedBy", "merged_by"),
            ):
                if graphql_field not in node:
                    pull_payload.pop(rest_key, None)
            children["pull"] = pull_payload
            if closing_more:
                children["closing_refs_incomplete"] = True

        # Commit messages (issue #27): independent of the pull gate — a
        # capability mask can drop baseRefName/mergedAt while commits answer.
        commits_conn = node.get("commits")
        if isinstance(commits_conn, dict) and "nodes" in commits_conn:
            commit_nodes, commits_more = _carried_connection(commits_conn)
            children["pr_commits"] = [
                {
                    "sha": ((c.get("commit") or {}).get("oid")),
                    "message": _commit_message(c.get("commit") or {}),
                }
                for c in commit_nodes
            ]
            if commits_more:
                children["pr_commits_incomplete"] = True

        link_fields = (
            "blockedBy",
            "parent",
            "duplicateOf",
            "closedByPullRequestsReferences",
        )
        if any(field in node for field in link_fields):
            def _link_node(raw_node: object) -> dict | None:
                """One link node, the cleared marker (None) or the malformed
                sentinel (issue #53). JSON null is a CLEARED value — no
                parent / not a duplicate — and still retracts; a non-dict
                node or one whose number does not coerce is MALFORMED and
                must degrade the connection to union-only. The old mapping
                turned both shapes into None, which presented a silently
                cleared connection as complete and retracted the stored
                edge."""
                if raw_node is None:
                    return None
                if not isinstance(raw_node, dict):
                    return _MALFORMED_LINK_NODE
                number = _int_or_none(raw_node.get("number"))
                if number is None:
                    return _MALFORMED_LINK_NODE
                repo_ref = raw_node.get("repository")
                return {
                    "number": number,
                    "repo": repo_ref.get("nameWithOwner")
                    if isinstance(repo_ref, dict)
                    else None,
                }

            links: dict = {}
            overflowed: list[str] = []

            if "blockedBy" in node:
                blocked_nodes, blocked_more = _carried_connection(node.get("blockedBy"))
                links["blocked_by"] = [_link_node(n) for n in blocked_nodes]
                if blocked_more or any(
                    n is _MALFORMED_LINK_NODE for n in links["blocked_by"]
                ):
                    overflowed.append("blocked_by")
            if "parent" in node:
                parent_node = _link_node(node.get("parent"))
                links["parent"] = parent_node
                if parent_node is _MALFORMED_LINK_NODE:
                    overflowed.append("parent")
            if "duplicateOf" in node:
                duplicate_node = _link_node(node.get("duplicateOf"))
                links["duplicate_of"] = duplicate_node
                if duplicate_node is _MALFORMED_LINK_NODE:
                    overflowed.append("duplicate_of")
            if "closedByPullRequestsReferences" in node:
                open_nodes, open_more = _carried_connection(
                    node.get("closedByPullRequestsReferences")
                )
                links["open_prs"] = [_link_node(n) for n in open_nodes]
                if open_more or any(
                    n is _MALFORMED_LINK_NODE for n in links["open_prs"]
                ):
                    overflowed.append("open_prs")
            children["links"] = links
            if overflowed:
                children["links_incomplete"] = overflowed

        if node.get("timelineItems") is not None:
            timeline_conn = node.get("timelineItems")
            events, timeline_more = _carried_connection(
                timeline_conn,
                lambda payload: _timeline_count_incomplete(
                    {**payload, "_kind": kind}
                ),
            )
            children["timeline"] = [_timeline_event(e) for e in events]
            # The completeness decision and the cursor decision use the SAME
            # predicate: a page that did not render faithfully (a non-dict
            # container, a non-list `nodes`, a non-dict OR NULL `pageInfo`, a
            # dropped node, or an initial page that counts more than it
            # returned while claiming to be last) leaves the section
            # unfetchable. Relying on `_carried_connection` alone missed the
            # null-pageInfo shape — `_connection` reads a null pageInfo as
            # `{}` (complete), so the flag was never set and
            # `write_item_events` replaced the stored rows with the page's
            # subset (issue #53, review PRR-004). No cursor is emitted for an
            # unfaithful page, so `_complete_timeline` cannot drain past a
            # prefix it only partly saw.
            faithful = _page_rendered_faithfully(
                timeline_conn, initial=True, kind=kind
            )
            if timeline_more or not faithful:
                children["timeline_incomplete"] = True
                if faithful:
                    children["timeline_cursor"] = timeline_conn.get("pageInfo").get(
                        "endCursor"
                    )
        return children

    # -- deletion oracle ----------------------------------------------------

    def check_deleted(
        self, numbers: list[int], corroborator=None
    ) -> dict[int, str]:
        """Existence probe over stored numbers — the ONE owner of chunking
        and of the corroboration truth table (issue #5 AC5, issue #66 AC2).

        A number is reported deleted only when neither its issue nor its
        pullRequest node resolves. GraphQL cannot distinguish a transferred
        issue from a deleted one in this repo, so the verdict is always
        'deleted' here; sources with richer signals may report
        'transferred'.

        The truth table, per chunk:

        * **no corroborator offered** (a one-argument call, or a caller
          that passes None) — EXACTLY the base contract: a chunk that
          resolves nothing raises, because an all-null answer cannot be
          told apart from a repo-wide visibility change or a silently
          degraded response.
        * **a witness that resolves** corroborates a chunk that resolves
          nothing: those candidates are genuinely gone, and the witness
          itself never becomes a verdict.
        * **a witness that resolves nothing** is the same evidentiary class
          as the base refusal — deleted since the listing, or a degraded
          response — so it raises rather than mass-marking.
        * **no witness available** (the all-gone window, where every listed
          item is a candidate): ONE independent ``probe_repository()`` read
          per all-gone CHUNK decides — readable marks, unreadable raises.
          The chunk is the evidentiary unit (the same 50 candidates are
          being marked together), so a >50-item window costs ceil(n/50)
          reads, never one read for the whole pass.

        The caller (sync) buffers every verdict and marks only after this
        returns, so any raise here marks nothing."""
        gone: dict[int, str] = {}
        unique = sorted({int(n) for n in numbers})
        for start in range(0, len(unique), GRAPHQL_DELETED_PAGE):
            chunk = unique[start:start + GRAPHQL_DELETED_PAGE]
            witness: int | None = None
            if callable(corroborator):
                offered = corroborator()
                witness = int(offered) if offered is not None else None
            aliases: list[str] = []
            for n in chunk:
                aliases.append(f"i{n}: issue(number: {n}) {{ number }}")
                aliases.append(f"p{n}: pullRequest(number: {n}) {{ number }}")
            if witness is not None and witness not in chunk:
                # The witness rides the SAME query, so a degraded response
                # cannot be mistaken for a dead witness (both would fail the
                # same read, and the raise is the safe direction either way).
                aliases.append(
                    f"iw{witness}: issue(number: {witness}) {{ number }}"
                )
                aliases.append(
                    f"pw{witness}: pullRequest(number: {witness}) {{ number }}"
                )
            query = (
                "query { rateLimit { remaining resetAt } "
                f"repository(owner: {_q(self.owner)}, name: {_q(self.repo)}) {{ "
                + " ".join(aliases) + " } }"
            )
            payload = self._graphql(query)
            repo = payload.get("repository")
            if not isinstance(repo, dict):
                raise GitHubError("unexpected graphql repository payload")

            def _resolves(n: int, _repo=repo) -> bool:
                # Both alias shapes: a chunk member is queried as i{n}/p{n},
                # a witness riding alongside as iw{n}/pw{n}.
                return (
                    _repo.get(f"i{n}") is not None
                    or _repo.get(f"p{n}") is not None
                    or _repo.get(f"iw{n}") is not None
                    or _repo.get(f"pw{n}") is not None
                )

            resolved = sum(1 for n in chunk if _resolves(n))
            if resolved == 0:
                if not callable(corroborator):
                    # Legacy/no-witness shape: the base all-null refusal.
                    raise GitHubError(
                        "deletion probe resolved no nodes for a whole chunk; "
                        "refusing to mark items gone without corroboration"
                    )
                if witness is None:
                    # The all-gone window: no listed item is left to vouch
                    # for the candidates, so ONE independent read of the
                    # repository decides (issue #66 AC2).
                    if not self.probe_repository():
                        raise GitHubError(
                            "deletion probe found no live nodes and the"
                            " repository is not readable; refusing to mark"
                            " items gone without corroboration",
                            status=404,
                        )
                elif not _resolves(witness):
                    # A dead witness: deleted since the listing, or a
                    # response that cannot be trusted. Same evidentiary
                    # class as the base refusal — refuse to mass-mark.
                    raise GitHubError(
                        "deletion probe witness resolved no nodes; "
                        "refusing to mark items gone without corroboration"
                    )
                # Corroborated (or repository-read readable): every
                # candidate in this chunk is genuinely gone.
                for n in chunk:
                    if n != witness:
                        gone[n] = "deleted"
                continue
            for n in chunk:
                if not _resolves(n):
                    gone[n] = "deleted"
        return gone
