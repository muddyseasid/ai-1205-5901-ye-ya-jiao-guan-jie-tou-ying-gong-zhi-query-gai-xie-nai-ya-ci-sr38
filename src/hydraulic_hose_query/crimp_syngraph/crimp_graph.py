"""Tarjan SCC condensation and pressure-guarded constrained beam search over synonym edges."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from .contracts import (
    CrimpCycleAudit,
    DownrateBlockReceipt,
    RewriteBranch,
    SynonymEdge,
)

# Resolve a node's rated working pressure at an exact dash size.
# Returns (mpa, missing_spec): ``mpa`` is None when the node is not pressure-rated
# (threads/aliases); ``missing_spec`` is True when the node names a hose series that
# has no rating for that dash in the active pressure edition.
DashRatingResolver = Callable[[str, str], "tuple[float | None, bool]"]


@dataclass(frozen=True)
class CompiledSynonymDag:
    """Cycle-free adjacency graph produced after Tarjan SCC condensation."""

    edition_id: str
    config_hash: str
    adjacency: dict[str, tuple[SynonymEdge, ...]]
    broken_cycles: tuple[CrimpCycleAudit, ...]
    node_to_rep: dict[str, str]


def tarjan_scc(nodes: list[str], adjacency: dict[str, list[SynonymEdge]]) -> list[list[str]]:
    """Compute strongly connected components using iterative-safe Tarjan DFS."""
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    components: list[list[str]] = []

    def strongconnect(node: str) -> None:
        nonlocal index_counter
        indices[node] = index_counter
        lowlink[node] = index_counter
        index_counter += 1
        stack.append(node)
        on_stack.add(node)

        for edge in adjacency.get(node, []):
            nxt = edge.dst
            if nxt not in indices:
                strongconnect(nxt)
                lowlink[node] = min(lowlink[node], lowlink[nxt])
            elif nxt in on_stack:
                lowlink[node] = min(lowlink[node], indices[nxt])

        if lowlink[node] == indices[node]:
            scc: list[str] = []
            while True:
                member = stack.pop()
                on_stack.remove(member)
                scc.append(member)
                if member == node:
                    break
            components.append(sorted(scc))

    for node in sorted(nodes):
        if node not in indices:
            strongconnect(node)
    return components


def compile_cycle_free_dag(
    edges: list[SynonymEdge],
    edition_id: str,
    config_hash: str,
) -> CompiledSynonymDag:
    """Break synonym cycles via Tarjan SCC while preserving pressure monotonicity."""
    node_set: set[str] = set()
    raw_adj: dict[str, list[SynonymEdge]] = {}
    for edge in edges:
        node_set.add(edge.src)
        node_set.add(edge.dst)
        raw_adj.setdefault(edge.src, []).append(edge)

    sccs = tarjan_scc(sorted(node_set), raw_adj)
    node_to_rep: dict[str, str] = {}
    broken_cycles: list[CrimpCycleAudit] = []

    for scc in sccs:
        rep = sorted(scc, key=lambda name: (0 if name.startswith("EN85") else 1, name))[0]
        for member in scc:
            node_to_rep[member] = rep

        scc_set = set(scc)
        self_loops = [
            (e.src, e.dst)
            for src in scc
            for e in raw_adj.get(src, [])
            if e.dst in scc_set and (len(scc) > 1 or e.src == e.dst)
        ]
        if len(scc) > 1 or self_loops:
            broken_cycles.append(
                CrimpCycleAudit(
                    scc_nodes=tuple(scc),
                    representative=rep,
                    broken_edges=tuple(sorted(set(self_loops))),
                )
            )

    dag_adj_mut: dict[str, list[SynonymEdge]] = {}
    seen_pairs: set[tuple[str, str, str]] = set()
    for edge in edges:
        # Preserve peer links inside an SCC only as non-cyclic forward aliases from non-rep to rep,
        # and eliminate rep-originated back-edges inside the same SCC.
        src_rep = node_to_rep[edge.src]
        dst_rep = node_to_rep[edge.dst]
        if src_rep == dst_rep:
            if edge.src != dst_rep and edge.dst == dst_rep:
                key = (edge.src, dst_rep, edge.relation)
                if key not in seen_pairs:
                    seen_pairs.add(key)
                    dag_adj_mut.setdefault(edge.src, []).append(edge)
            continue
        key = (edge.src, edge.dst, edge.relation)
        if key not in seen_pairs:
            seen_pairs.add(key)
            dag_adj_mut.setdefault(edge.src, []).append(edge)

    frozen_adj: dict[str, tuple[SynonymEdge, ...]] = {}
    for src, out_edges in dag_adj_mut.items():
        out_edges.sort(key=lambda e: (-e.weight, e.dst, e.relation))
        frozen_adj[src] = tuple(out_edges)

    return CompiledSynonymDag(
        edition_id=edition_id,
        config_hash=config_hash,
        adjacency=frozen_adj,
        broken_cycles=tuple(broken_cycles),
        node_to_rep=node_to_rep,
    )


def constrained_beam_rewrite(
    dag: CompiledSynonymDag,
    root_terms: list[str],
    required_mpa: float,
    beam_width: int = 6,
    max_depth: int = 3,
    query_dash: str | None = None,
    resolve_dash_mpa: DashRatingResolver | None = None,
) -> tuple[tuple[RewriteBranch, ...], tuple[DownrateBlockReceipt, ...]]:
    """Expand root terms using bounded beam search while blocking high-to-low downrates.

    When ``query_dash`` and ``resolve_dash_mpa`` are supplied, every candidate's pressure
    floor is read at the queried dash instead of a single graph-wide rating. This catches
    same-series cross-dash substitutions whose rating collapses (e.g. 4SH-12 42 MPa ->
    4SH-16 38 MPa) and refuses to treat a series lacking that dash spec as a same-dash part.
    Candidates that only differ by dash are still surfaced as ``CROSS_DASH`` emergency clues.
    """
    if beam_width <= 0 or max_depth <= 0:
        raise ValueError("beam_width and max_depth must be positive")
    use_dash = query_dash is not None and resolve_dash_mpa is not None

    blocked: list[DownrateBlockReceipt] = []
    blocked_keys: set[tuple[str, str]] = set()
    finished: list[RewriteBranch] = []

    def dash_rating(node: str) -> tuple[float | None, bool]:
        if not use_dash:
            return None, False
        return resolve_dash_mpa(query_dash, node)  # type: ignore[misc]

    root_mpa: dict[str, float] = {}
    for root in root_terms:
        if not root:
            continue
        if use_dash:
            head_mpa, _missing = dash_rating(root)
        else:
            head_mpa, _missing = None, False
        eff_head = head_mpa if head_mpa is not None else required_mpa
        root_mpa[root] = eff_head
        frontier = [((root,), 1.0, eff_head, ())]
        _expand_frontier(
            dag=dag,
            frontier=frontier,
            required_mpa=required_mpa,
            max_depth=max_depth,
            beam_width=beam_width,
            query_dash=query_dash,
            use_dash=use_dash,
            dash_rating=dash_rating,
            finished=finished,
            blocked=blocked,
            blocked_keys=blocked_keys,
        )

    dedup_branches: dict[tuple[str, ...], RewriteBranch] = {}
    for br in finished:
        existing = dedup_branches.get(br.path)
        if existing is None or br.cumulative_score > existing.cumulative_score:
            dedup_branches[br.path] = br

    sorted_branches = sorted(
        dedup_branches.values(),
        key=lambda b: (-b.cumulative_score, len(b.path), b.path),
    )[:beam_width]
    return tuple(sorted_branches), tuple(blocked)


def _expand_frontier(
    *,
    dag: CompiledSynonymDag,
    frontier: list[tuple[tuple[str, ...], float, float, tuple[str, ...]]],
    required_mpa: float,
    max_depth: int,
    beam_width: int,
    query_dash: str | None,
    use_dash: bool,
    dash_rating: Callable[[str], tuple[float | None, bool]],
    finished: list[RewriteBranch],
    blocked: list[DownrateBlockReceipt],
    blocked_keys: set[tuple[str, str]],
) -> None:
    """Run one bounded beam search from a prepared frontier, appending branches/receipts."""
    for _depth in range(max_depth):
        if not frontier:
            break
        next_frontier: list[tuple[tuple[str, ...], float, float, tuple[str, ...]]] = []
        for path, score, cur_mpa, rels in frontier:
            head = path[-1]
            candidates = list(dag.adjacency.get(head, ()))
            rep = dag.node_to_rep.get(head)
            if rep and rep != head:
                candidates.extend(dag.adjacency.get(rep, ()))

            for edge in candidates:
                if edge.dst in path:
                    continue

                if use_dash:
                    # Ratings are read at the QUERIED bore, so a same-series cross-dash
                    # swap whose rating collapses is caught, and a series that has no
                    # rating at that bore is never presented as a same-bore substitute.
                    dst_dash_mpa, dst_missing = dash_rating(edge.dst)
                    src_dash_mpa, _src_missing = dash_rating(edge.src)
                    target_mpa = dst_dash_mpa if dst_dash_mpa is not None else edge.dst_mpa
                    source_mpa = src_dash_mpa if src_dash_mpa is not None else edge.src_mpa

                    if dst_dash_mpa is None and dst_missing:
                        # Known hose series but the active edition lists no rating for this
                        # bore: it can never be a same-bore substitute. Surface it as an
                        # explicitly-labelled CROSS_DASH emergency clue, ranked below same-bore
                        # matches, using its coarse graph rating only for the downrate guard.
                        coarse_dst = edge.dst_mpa
                        coarse_src = edge.src_mpa
                        if coarse_dst + 1e-6 < coarse_src or coarse_dst + 1e-6 < required_mpa:
                            _record_block(
                                blocked,
                                blocked_keys,
                                edge,
                                coarse_src,
                                coarse_dst,
                                max(required_mpa, cur_mpa, coarse_src),
                                query_dash,
                                f"Blocked cross-bore substitute lacking {query_dash} bore spec with "
                                f"inadequate rating: {edge.src}({coarse_src}MPa) -> "
                                f"{edge.dst}({coarse_dst}MPa), no -{query_dash} rating",
                            )
                            continue
                        branch = RewriteBranch(
                            path=path + (edge.dst,),
                            terminal_node=edge.dst,
                            cumulative_score=score * edge.weight,
                            min_branch_mpa=min(cur_mpa, coarse_dst) if cur_mpa > 0 else coarse_dst,
                            relations=rels + (edge.relation,),
                            match_kind="CROSS_DASH",
                            target_dash=query_dash,
                            target_mpa=coarse_dst,
                            dash_spec_missing=True,
                        )
                        finished.append(branch)
                        next_frontier.append(
                            (path + (edge.dst,), branch.cumulative_score, branch.min_branch_mpa, branch.relations)
                        )
                        continue

                    floor_mpa = max(required_mpa, cur_mpa, source_mpa if dst_dash_mpa is not None else 0.0)
                    if dst_dash_mpa is not None and target_mpa + 1e-6 < floor_mpa:
                        _record_block(
                            blocked,
                            blocked_keys,
                            edge,
                            source_mpa,
                            target_mpa,
                            floor_mpa,
                            query_dash,
                            f"Blocked inadequate pressure at bore {query_dash}: "
                            f"{edge.src}({source_mpa}MPa) -> {edge.dst}({target_mpa}MPa), "
                            f"floor {floor_mpa}MPa",
                        )
                        continue
                    match_kind = "SAME_DASH"
                    branch_mpa = target_mpa
                else:
                    source_mpa = edge.src_mpa
                    target_mpa = edge.dst_mpa
                    if target_mpa + 1e-6 < source_mpa or target_mpa + 1e-6 < required_mpa:
                        _record_block(
                            blocked,
                            blocked_keys,
                            edge,
                            source_mpa,
                            target_mpa,
                            max(required_mpa, edge.src_mpa, cur_mpa),
                            query_dash,
                            f"Blocked high-to-low pressure downrate: {edge.src}({source_mpa}MPa) "
                            f"-> {edge.dst}({target_mpa}MPa) below floor "
                            f"{max(required_mpa, edge.src_mpa, cur_mpa)}MPa",
                        )
                        continue
                    match_kind = "SAME_DASH"
                    branch_mpa = target_mpa

                new_score = score * edge.weight
                new_path = path + (edge.dst,)
                new_rels = rels + (edge.relation,)
                min_mpa = min(cur_mpa, branch_mpa) if cur_mpa > 0 else branch_mpa
                branch = RewriteBranch(
                    path=new_path,
                    terminal_node=edge.dst,
                    cumulative_score=new_score,
                    min_branch_mpa=min_mpa,
                    relations=new_rels,
                    match_kind=match_kind,
                    target_dash=query_dash,
                    target_mpa=target_mpa,
                    dash_spec_missing=False,
                )
                finished.append(branch)
                next_frontier.append((new_path, new_score, branch_mpa, new_rels))

        next_frontier.sort(key=lambda item: (-item[1], item[0]))
        frontier = next_frontier[:beam_width]


def _record_block(
    blocked: list[DownrateBlockReceipt],
    blocked_keys: set[tuple[str, str]],
    edge: SynonymEdge,
    source_mpa: float,
    target_mpa: float,
    required_mpa: float,
    query_dash: str | None,
    reason: str,
) -> None:
    pair = (edge.src, edge.dst)
    if pair in blocked_keys:
        return
    blocked_keys.add(pair)
    blocked.append(
        DownrateBlockReceipt(
            source_node=edge.src,
            target_node=edge.dst,
            source_mpa=source_mpa,
            target_mpa=target_mpa,
            required_mpa=required_mpa,
            reason=reason,
            edition_id="",
            config_hash="",
            query_dash=query_dash,
        )
    )


def annotate_block_receipts(
    blocked: list[DownrateBlockReceipt],
    edition_id: str,
    config_hash: str,
) -> tuple[DownrateBlockReceipt, ...]:
    """Stamp every interception voucher with the edition/config_hash that produced it."""
    return tuple(
        DownrateBlockReceipt(
            source_node=item.source_node,
            target_node=item.target_node,
            source_mpa=item.source_mpa,
            target_mpa=item.target_mpa,
            required_mpa=item.required_mpa,
            reason=item.reason,
            edition_id=edition_id,
            config_hash=config_hash,
            query_dash=item.query_dash,
        )
        for item in blocked
    )
