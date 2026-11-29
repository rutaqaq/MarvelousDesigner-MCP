"""Convert MD shape-perimeter seam parameters to local edge coverage in mm."""

from collections import defaultdict
from itertools import accumulate

from .topology import map_shape


def connectivity(memberships):
    by_group = defaultdict(list)
    for i, groups in enumerate(memberships):
        for g in groups:
            by_group[g].append(i)
    remaining = set(range(len(memberships)))
    groups = []
    while remaining:
        todo = [min(remaining)]
        component = set(todo)
        while todo:
            for seam in memberships[todo.pop()]:
                neighbours = set(by_group[seam]) - component
                todo.extend(neighbours)
                component.update(neighbours)
        remaining -= component
        groups.append(
            dict(group_index=len(groups), pattern_indices=sorted(component), pattern_count=len(component))
        )
    return groups


def uncovered(intervals, bounds, tolerance):
    lo, hi = bounds
    if not 0 <= lo < hi <= 1:
        raise ValueError("Expected range must have increasing bounds in [0,1]")
    gaps = []
    cursor = lo
    for a, b in sorted(intervals):
        if b <= cursor or a >= hi:
            continue
        if a - cursor > tolerance:
            gaps.append([cursor, a])
        cursor = max(cursor, b)
    if hi - cursor > tolerance:
        gaps.append([cursor, hi])
    return gaps


def shape_table(snapshot):
    shapes = {}
    raw = {v["ID"]: v for v in snapshot["raw"]["PatternList"]}
    for info, native in zip(snapshot["patterns"], snapshot["native"]):
        r = raw[info["uuid"]]
        if native["Pattern name"] != info["name"]:
            raise ValueError("Pattern enumeration changed")
        children = [n for n in native.get("Children Information", []) if "Shape index" in n]
        pairs = [(r["ID"], r["ShapeInfo"], native, None)]
        for child in r.get("InternalLineList", []):
            matches = [n for n in children if map_shape(child, n)]
            if len(matches) != 1:
                raise ValueError(f"Cannot uniquely identify internal shape {child['ID']}")
            index = int(matches[0]["Shape index"])
            if any(other[3] == index for other in pairs):
                raise ValueError(f"Multiple internal shapes map to index {index}")
            pairs.append((child["ID"], child, matches[0], index))
        for ident, shape, n, child_index in pairs:
            mapped = map_shape(shape, n)
            if mapped is None:
                raise ValueError(f"Cannot identify runtime edges of shape {ident}")
            lengths = [float(e["Line length"]) for e in mapped[1]]
            total = sum(lengths)
            if not total or min(lengths) <= 0:
                raise ValueError(f"Zero length geometry in {ident}")
            shapes[ident] = dict(
                pattern_index=info["pattern_index"],
                child_index=child_index,
                lengths=lengths,
                total=total,
                bounds=[0] + [v / total for v in accumulate(lengths)],
            )
    return shapes


def audit(snapshot, a):
    shapes = shape_table(snapshot)
    names = snapshot["groups"]
    group_indices = {n: i for i, n in enumerate(names)}
    if len(group_indices) != len(names):
        raise ValueError("Sewing group names are ambiguous")
    raw_groups = snapshot["raw"].get("SeamLinePairGroupList", [])
    if sorted(g["Name"] for g in raw_groups) != sorted(names):
        raise ValueError("Sewing group enumeration changed")
    patterns = snapshot["patterns"]
    targets = set(a.get("pattern_indices") or range(len(patterns)))
    if not targets <= set(range(len(patterns))):
        raise ValueError("Invalid target pattern")
    coverage, annotations = defaultdict(list), defaultdict(list)
    for item in a.get("edge_expectations", []):
        annotations[(item["pattern_index"], item.get("child_index"), item["line_index"])].append(item)
    memberships = [[] for _ in patterns]
    checks, issues = [], []

    def split(side, group):
        s = shapes[side["ShapeID"]]
        pi, child = s["pattern_index"], s["child_index"]
        lo, hi = sorted(side["LengthParam"].values())
        if not 0 <= lo <= hi <= 1.000001:
            raise ValueError("Invalid native perimeter parameters")
        out = []
        for j, (start, end) in enumerate(zip(s["bounds"], s["bounds"][1:])):
            left, right = max(start, lo), min(end, hi)
            if right - left <= 1e-7:
                continue
            interval = [(left - start) / (end - start), (right - start) / (end - start)]
            coverage[pi, child, j].append((interval, group))
            out.append(
                dict(
                    pattern_index=pi,
                    child_index=child,
                    line_index=j,
                    range=interval,
                    length_mm=(right - left) * s["total"],
                )
            )
        memberships[pi].append(group)
        return out

    for g in raw_groups:
        number = group_indices[g["Name"]]
        for pair in g["PairList"]:
            first, second = pair["First"], pair["Second"]
            left, right = split(first, number), split(second, number)
            if not any(s["pattern_index"] in targets for s in left + right):
                continue
            lengths = [sum(v["length_mm"] for v in side) for side in (left, right)]
            delta = abs(lengths[0] - lengths[1])
            pct = 100 * delta / max(lengths) if max(lengths) else 0.0
            checks.append(
                dict(
                    group_index=number,
                    side_a=left,
                    side_b=right,
                    direction_a=first["Direction"],
                    direction_b=second["Direction"],
                    direction_consistent=all(
                        end["Direction"] == (end["LengthParam"]["fEnd"] > end["LengthParam"]["fStart"])
                        for end in (first, second)
                    ),
                    length_diff_mm=delta,
                    length_diff_pct=pct,
                    length_warning=pct > a["length_diff_tolerance_pct"],
                )
            )
            if pct > a["length_diff_tolerance_pct"]:
                issues.append(
                    dict(
                        issue_type="LENGTH_MISMATCH",
                        group_index=number,
                        length_diff_pct=pct,
                        pattern_indices=sorted({s["pattern_index"] for s in left + right}),
                    )
                )
    edges, openings = [], []
    for s in shapes.values():
        i, child = s["pattern_index"], s["child_index"]
        if i not in targets:
            continue
        for j, length in enumerate(s["lengths"]):
            key = (i, child, j)
            intervals = [v[0] for v in coverage[key]]
            for role in annotations.pop(key, [dict(role="unspecified")]):
                gaps = uncovered(intervals, role.get("expected_range", [0, 1]), a["coverage_gap_tolerance"])
                row = dict(
                    pattern_index=i,
                    pattern_name=patterns[i]["name"],
                    child_index=child,
                    line_index=j,
                    edge_length_mm=length,
                    role=role["role"],
                    covered_intervals=intervals,
                    uncovered_intervals=gaps,
                    group_indices=sorted({v[1] for v in coverage[key]}),
                )
                edges.append(row)
                if row["role"] in ("open", "hem"):
                    openings.append(row)
                elif row["role"] == "expected_seam" and gaps:
                    issues.append(dict(issue_type="UNCOVERED_EXPECTED_SEAM", **row))
    if annotations:
        raise ValueError(f"Expectations refer to unknown or unselected edges: {list(annotations)}")
    return dict(
        status="SUCCEEDED",
        source=dict(topology_and_stitches="md_native_api", interval_coverage_and_gaps="mcp_server_computed"),
        summary=dict(
            audited_pattern_count=len(targets),
            total_sewing_groups=len(names),
            issue_count=len(issues),
            orphan_pattern_indices=sorted(i for i in targets if not memberships[i]),
            connectivity_groups=connectivity(memberships),
        ),
        edges=edges,
        issues=issues,
        acknowledged_openings=openings,
        seam_checks=checks,
    )
