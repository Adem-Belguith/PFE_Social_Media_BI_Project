"""
Hashtag co-occurrence graph features.

Phase 3a step 7.

What this gives you
-------------------
Three graph-theoretic signals per hashtag that no frequency-based scoring
can capture:

  pagerank             - global "influence" in the co-occurrence network.
                         Reflects not just how often the hashtag appears,
                         but how often it co-occurs with OTHER influential
                         hashtags. A niche hashtag that only ever shows up
                         alongside top hashtags inherits some of their rank.

  betweenness_centrality - "bridge" score. High betweenness means the
                         hashtag connects otherwise-separate topic clusters.
                         Removing it would fragment the network. Useful for
                         "bridge content" recommendations.

  community_id        - Louvain modularity-optimal community assignment.
                         Hashtags that frequently co-occur land in the same
                         community. Implicit topic clustering without
                         specifying number of clusters up front.

  community_label     - the highest-PageRank hashtag in each community,
                         used as a human-readable name for the community
                         in Power BI legends.

  community_size      - cardinality of the community. Useful for filtering
                         out singleton/noise communities in the dashboard.

Why graph features matter for a thesis
--------------------------------------
The previous performance_tier was a simple percentile bin on total
impressions. Network features add a different dimension: a niche hashtag
with low impressions but HIGH PageRank in a clique of viral hashtags is
interesting in a way the percentile tier can't capture. The thesis
chapter on hashtag analysis can show both side by side: percentile tier
vs network role.

Algorithm choices
-----------------
Co-occurrence graph: undirected, weighted by count of posts that include
both hashtags. Symmetric by construction. Self-loops excluded.

PageRank: weighted, networkx default damping=0.85.

Betweenness: weighted, normalised (divided by (n-1)(n-2)/2 for undirected),
exact (small-graph regime — < 100 hashtags makes O(V*E) trivial).

Louvain: networkx 3.0+ built-in `community.louvain_communities`, weighted,
seed=42 for reproducibility (Louvain is stochastic without a seed).

All three handle isolated nodes and disconnected components without
manual special-casing.
"""

from __future__ import annotations

import logging
from collections import Counter, defaultdict

import networkx as nx
import pandas as pd

log = logging.getLogger(__name__)


# Hashtag -> topic for human-readable community labels. Auto-discovered Louvain
# communities have no inherent name; labelling by the highest-PageRank member
# produced confusing names (a whole region cluster called "#monastir"). Instead
# we name each community by the DOMINANT topic of its members. An EXACT map is
# used (not substring keywords) because short tokens like "ia" falsely matched
# "med-IA" / "entrepreneur-IA-t". Unknown tags fall back to substring keywords.
_HASHTAG_TOPIC_MAP = {
    "techtn": "Tech", "techpulse": "Tech", "ia": "Tech", "innovation": "Tech",
    "data": "Tech", "transformationdigitale": "Tech", "startupstories": "Tech",
    "socialmedia": "Tech",
    "business": "Business", "businesstn": "Business", "finance": "Business",
    "financeweekly": "Business", "economie": "Business", "marketwatch": "Business",
    "gestion": "Business", "investissement": "Business", "pme": "Business",
    "entrepreneuriat": "Business", "leadership": "Business",
    "bizerte": "Regions", "gabes": "Regions", "gabès": "Regions", "kairouan": "Regions",
    "monastir": "Regions", "nabeul": "Regions", "sfax": "Regions", "sousse": "Regions",
    "tunis": "Regions",
    "actualite": "Media", "media": "Media", "newsroom": "Media", "tunisie": "Media",
    "interview": "Media", "guestoftheday": "Media", "video": "Media",
}
_TOPIC_KEYWORDS = [
    ("Tech",     ("tech", "innov", "digital", "startup")),
    ("Business", ("business", "finance", "econom", "gestion", "invest", "pme",
                  "entrepre", "leader")),
    ("Regions",  ("bizerte", "kairouan", "monastir", "nabeul", "sfax", "sousse")),
]


def _tag_topic(tag: str) -> str:
    """Topic of a hashtag for community labelling (exact map, keyword fallback)."""
    t = tag.lstrip("#").lower().strip()
    if t in _HASHTAG_TOPIC_MAP:
        return _HASHTAG_TOPIC_MAP[t]
    for label, kws in _TOPIC_KEYWORDS:
        if any(k in t for k in kws):
            return label
    return "Media"


COOCCURRENCE_SQL = """
    SELECT
        h.post_id,
        LOWER(TRIM(h.hashtag)) AS hashtag
    FROM staging.raw_post_hashtags h
    JOIN staging.raw_posts p ON p.post_id = h.post_id
    WHERE p.is_deleted = FALSE
      AND TRIM(h.hashtag) <> ''
"""


def build_cooccurrence_graph(conn) -> nx.Graph:
    """Pull (post_id, hashtag) pairs and build the weighted undirected graph.

    Each hashtag is a node. Each pair of hashtags appearing in the same
    post adds 1 to that pair's edge weight. Self-loops are skipped.
    Hashtags that only appear alone are added as isolated nodes so they
    still receive PageRank/community scores.
    """
    cur = conn.cursor()
    try:
        cur.execute(COOCCURRENCE_SQL)
        rows = cur.fetchall()
    finally:
        cur.close()

    post_to_tags: dict[str, set[str]] = defaultdict(set)
    for post_id, tag in rows:
        post_to_tags[post_id].add(tag)

    edge_weights: dict[tuple[str, str], int] = defaultdict(int)
    all_tags: set[str] = set()
    for tags in post_to_tags.values():
        all_tags |= tags
        if len(tags) < 2:
            continue
        sorted_tags = sorted(tags)
        # Iterate over unique unordered pairs.
        for i, t1 in enumerate(sorted_tags):
            for t2 in sorted_tags[i + 1:]:
                edge_weights[(t1, t2)] += 1

    g = nx.Graph()
    for tag in all_tags:
        g.add_node(tag)
    for (t1, t2), w in edge_weights.items():
        g.add_edge(t1, t2, weight=w)

    log.info(
        f"[graph] co-occurrence: {g.number_of_nodes()} hashtags, "
        f"{g.number_of_edges()} edges, "
        f"{nx.number_connected_components(g)} connected components"
    )
    return g


def compute_features(g: nx.Graph) -> pd.DataFrame:
    """Compute PageRank + betweenness + Louvain community per node.

    Returns a DataFrame indexed by hashtag with one column per feature,
    ready to merge onto warehouse.ml_hashtag_performance.
    """
    if g.number_of_nodes() == 0:
        return pd.DataFrame(columns=[
            "hashtag", "pagerank", "betweenness_centrality",
            "community_id", "community_size", "community_label",
        ])

    # PageRank — fall back to uniform 1/N for edgeless graphs.
    if g.number_of_edges() > 0:
        pagerank = nx.pagerank(g, weight="weight")
    else:
        n = g.number_of_nodes()
        pagerank = {node: 1.0 / n for node in g.nodes()}

    # Betweenness — `weight` is treated as distance, so heavier edges
    # mean longer paths. For co-occurrence we want the OPPOSITE: stronger
    # ties should be shorter. Invert weights (use 1/w as the "distance").
    if g.number_of_edges() > 0:
        inv_g = g.copy()
        for _u, _v, data in inv_g.edges(data=True):
            data["distance"] = 1.0 / data.get("weight", 1)
        betweenness = nx.betweenness_centrality(
            inv_g, weight="distance", normalized=True
        )
    else:
        betweenness = {node: 0.0 for node in g.nodes()}

    # Louvain — every node ends up in exactly one community.
    if g.number_of_edges() > 0:
        communities = nx.community.louvain_communities(g, weight="weight", seed=42)
    else:
        # Edgeless: each node is its own community.
        communities = [{n} for n in g.nodes()]

    tag_to_cid: dict[str, int] = {}
    community_size: dict[int, int] = {}
    community_label: dict[int, str] = {}
    _used_labels: set[str] = set()
    # Process largest communities first so the cleanest topic name wins on ties.
    for cid, members in sorted(enumerate(communities), key=lambda x: -len(x[1])):
        community_size[cid] = len(members)
        # Label = the DOMINANT topic of the community's members (not an
        # arbitrary top-PageRank tag, which produced names like "#monastir").
        topic = Counter(_tag_topic(t) for t in members).most_common(1)[0][0]
        if topic in _used_labels:  # disambiguate rare topic collisions
            top_tag = max(members, key=lambda t: pagerank.get(t, 0.0))
            topic = f"{topic} ({top_tag})"
        _used_labels.add(topic)
        community_label[cid] = topic
        for tag in members:
            tag_to_cid[tag] = cid

    rows = []
    for tag in g.nodes():
        cid = tag_to_cid[tag]
        rows.append({
            "hashtag": tag,
            "pagerank": float(pagerank[tag]),
            "betweenness_centrality": float(betweenness[tag]),
            "community_id": int(cid),
            "community_size": int(community_size[cid]),
            "community_label": str(community_label[cid]),
        })

    df = pd.DataFrame(rows)
    log.info(
        f"[graph] features: {len(df)} hashtags, "
        f"{len(set(tag_to_cid.values()))} communities, "
        f"top-PageRank tags: "
        f"{df.nlargest(3, 'pagerank')['hashtag'].tolist()}"
    )
    return df


def compute_for_db(conn) -> pd.DataFrame:
    """Convenience: build graph + compute features in one call."""
    g = build_cooccurrence_graph(conn)
    return compute_features(g)
