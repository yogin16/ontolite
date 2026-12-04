"""Zero-dependency interactive SVG/HTML graph visualization for OntoLite graphs, neighborhoods, and retrievals."""

from __future__ import annotations

import html
import json
import uuid
from pathlib import Path
from typing import Any

_PALETTE = (
    "#2563eb",  # blue
    "#059669",  # emerald
    "#7c3aed",  # violet
    "#d97706",  # amber
    "#dc2626",  # red
    "#0891b2",  # cyan
    "#db2777",  # pink
    "#4f46e5",  # indigo
    "#65a30d",  # lime
    "#ea580c",  # orange
)


def _node_dict(ent: Any) -> dict[str, Any]:
    props = dict(getattr(ent, "props", {}) or {})
    pinned = dict(getattr(ent, "pinned_props", {}) or {})
    ext = dict(getattr(ent, "external_ids", {}) or {})
    return {
        "id": str(getattr(ent, "id", "")),
        "type": str(getattr(ent, "type", "Entity")),
        "name": str(getattr(ent, "name", "")),
        "key": str(props.get("key") or props.get("bates_number") or ext.get("bates") or ""),
        "revision": int(getattr(ent, "revision", 1) or 1),
        "pinned_props": pinned,
        "verified": bool(pinned),
        "props": props,
        "external_ids": ext,
    }


def _edge_dict(rel: Any) -> dict[str, Any]:
    return {
        "id": str(getattr(rel, "id", "")),
        "type": str(getattr(rel, "type", "RELATED")),
        "from": str(getattr(rel, "from_entity", "")),
        "to": str(getattr(rel, "to_entity", "")),
        "certified_by": getattr(rel, "certified_by", None),
        "props": dict(getattr(rel, "props", {}) or {}),
    }


def _extract_from_kb(
    kb: Any,
    *,
    center_id: str | None = None,
    depth: int = 1,
    type_name: str | None = None,
    limit: int = 60,
) -> dict[str, Any]:
    lim = max(1, min(int(limit or 60), 250))
    hops = max(1, min(int(depth or 1), 3))
    node_map: dict[str, dict[str, Any]] = {}
    edge_map: dict[str, dict[str, Any]] = {}

    if center_id:
        nb = kb.neighborhood(center_id)
        if nb.entity is not None:
            resolved_center = nb.entity.id
            node_map[resolved_center] = _node_dict(nb.entity)
            frontier = {resolved_center}
            visited = {resolved_center}
            for _ in range(hops):
                if not frontier or len(node_map) >= lim:
                    break
                adj = kb._adjacent_batch(sorted(frontier))
                next_frontier: set[str] = set()
                for nid in sorted(frontier):
                    for rel in adj.get(nid, []):
                        other_id = rel.to_entity if rel.from_entity == nid else rel.from_entity
                        if other_id not in node_map:
                            if len(node_map) >= lim:
                                continue
                            other = kb.entities.get(other_id)
                            if other is None:
                                continue
                            node_map[other.id] = _node_dict(other)
                        if rel.from_entity in node_map and rel.to_entity in node_map:
                            edge_map[rel.id] = _edge_dict(rel)
                        if other_id not in visited and other_id in node_map:
                            visited.add(other_id)
                            next_frontier.add(other_id)
                frontier = next_frontier
            center_id = resolved_center
    else:
        page = kb.entities.list(type=type_name or None, limit=lim)
        for ent in page.items:
            node_map[ent.id] = _node_dict(ent)
        if node_map:
            adj = kb._adjacent_batch(list(node_map.keys()))
            for nid, rels in adj.items():
                for rel in rels:
                    other_id = rel.to_entity if rel.from_entity == nid else rel.from_entity
                    if type_name and other_id not in node_map and len(node_map) < lim:
                        other = kb.entities.get(other_id)
                        if other is not None:
                            node_map[other.id] = _node_dict(other)
                    if rel.from_entity in node_map and rel.to_entity in node_map:
                        edge_map[rel.id] = _edge_dict(rel)

    return _finalize_graph(node_map, edge_map, center_id=center_id)


def _finalize_graph(
    node_map: dict[str, dict[str, Any]],
    edge_map: dict[str, dict[str, Any]],
    *,
    center_id: str | None = None,
) -> dict[str, Any]:
    # Mark nodes with certified incident edges as verified too.
    for edge in edge_map.values():
        if edge.get("certified_by"):
            if edge["from"] in node_map:
                node_map[edge["from"]]["verified"] = True
            if edge["to"] in node_map:
                node_map[edge["to"]]["verified"] = True
    nodes = sorted(node_map.values(), key=lambda n: (0 if n["id"] == center_id else 1, n["type"], n["name"]))
    edges = sorted(edge_map.values(), key=lambda e: (e["type"], e["from"], e["to"], e["id"]))
    types = sorted({n["type"] for n in nodes})
    type_colors = {t: _PALETTE[i % len(_PALETTE)] for i, t in enumerate(types)}
    return {
        "center_id": center_id,
        "node_count": len(nodes),
        "edge_count": len(edges),
        "types": types,
        "type_colors": type_colors,
        "nodes": nodes,
        "edges": edges,
    }


def extract_graph(
    source: Any,
    *,
    center_id: str | None = None,
    depth: int = 1,
    type_name: str | None = None,
    limit: int = 60,
) -> dict[str, Any]:
    """Extract a canonical JSON-serializable instance graph from a `KB`, `Neighborhood`, `Retrieval`, or `Subgraph`."""
    if isinstance(source, dict) and "nodes" in source and "edges" in source:
        node_map = {str(n["id"]): dict(n) for n in source["nodes"]}
        edge_map = {str(e.get("id") or f"{e['from']}|{e['type']}|{e['to']}"): dict(e) for e in source["edges"]}
        return _finalize_graph(node_map, edge_map, center_id=center_id or source.get("center_id"))

    # KB duck-type
    if hasattr(source, "entities") and hasattr(source, "neighborhood") and hasattr(source, "_adjacent_batch"):
        return _extract_from_kb(source, center_id=center_id, depth=depth, type_name=type_name, limit=limit)

    # Neighborhood duck-type
    if hasattr(source, "entity") and hasattr(source, "outgoing") and hasattr(source, "incoming"):
        node_map: dict[str, dict[str, Any]] = {}
        edge_map: dict[str, dict[str, Any]] = {}
        resolved_center = center_id
        if source.entity is not None:
            node_map[source.entity.id] = _node_dict(source.entity)
            resolved_center = resolved_center or source.entity.id
        for ent in (getattr(source, "neighbors", {}) or {}).values():
            node_map[ent.id] = _node_dict(ent)
        for rel in list(source.outgoing or []) + list(source.incoming or []):
            if rel.from_entity in node_map and rel.to_entity in node_map:
                edge_map[rel.id] = _edge_dict(rel)
        return _finalize_graph(node_map, edge_map, center_id=resolved_center)

    # Retrieval duck-type
    if hasattr(source, "subgraph") and hasattr(source.subgraph, "entities"):
        sub = source.subgraph
        node_map = {e.id: _node_dict(e) for e in (sub.entities or [])[:limit]}
        edge_map = {
            r.id: _edge_dict(r)
            for r in (sub.relations or [])
            if r.from_entity in node_map and r.to_entity in node_map
        }
        top_seed = source.seeds[0].id if getattr(source, "seeds", None) else None
        return _finalize_graph(node_map, edge_map, center_id=center_id or (top_seed if top_seed in node_map else None))

    # Subgraph duck-type
    if hasattr(source, "entities") and hasattr(source, "relations"):
        node_map = {e.id: _node_dict(e) for e in (source.entities or [])[:limit]}
        edge_map = {
            r.id: _edge_dict(r)
            for r in (source.relations or [])
            if r.from_entity in node_map and r.to_entity in node_map
        }
        return _finalize_graph(node_map, edge_map, center_id=center_id)

    raise TypeError(f"unsupported graph visualization source: {type(source).__name__}")


def render_graph_html(
    source: Any,
    *,
    title: str | None = None,
    center_id: str | None = None,
    depth: int = 1,
    type_name: str | None = None,
    limit: int = 60,
    height: int = 520,
    embedded: bool = False,
) -> str:
    """Render an interactive, 100% offline SVG/HTML graph widget for browsers or Jupyter notebooks."""
    graph = extract_graph(source, center_id=center_id, depth=depth, type_name=type_name, limit=limit)
    widget_id = "olviz_" + uuid.uuid4().hex[:10]
    heading = title
    if not heading:
        if hasattr(source, "query") and getattr(source, "query", None):
            heading = f"OntoLite Retrieval · {source.query}"
        elif graph.get("center_id") and graph["nodes"]:
            center_node = next((n for n in graph["nodes"] if n["id"] == graph["center_id"]), graph["nodes"][0])
            heading = f"OntoLite Neighborhood · {center_node['name']}"
        else:
            heading = "OntoLite Knowledge Graph"

    payload_json = json.dumps(graph, ensure_ascii=False).replace("</", "<\\/")
    safe_title = html.escape(heading)
    h_px = max(280, int(height))

    fragment = f"""<div id="{widget_id}" style="font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Inter,sans-serif;border:1px solid #e5e7eb;border-radius:10px;background:#ffffff;color:#111827;overflow:hidden;box-shadow:0 1px 3px rgba(15,23,42,.06);">
  <div style="padding:10px 14px;border-bottom:1px solid #e5e7eb;display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;background:#fafafa;">
    <div style="font-weight:700;font-size:13px;">{safe_title}</div>
    <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;font-size:11px;color:#6b7280;">
      <span data-role="stats">{graph["node_count"]} nodes · {graph["edge_count"]} edges</span>
      <input data-role="filter" type="search" placeholder="Filter nodes..." style="font-size:12px;padding:3px 8px;border:1px solid #d1d5db;border-radius:6px;width:165px;" />
    </div>
  </div>
  <div data-role="legend" style="padding:7px 14px;border-bottom:1px solid #f1f5f9;display:flex;gap:8px;flex-wrap:wrap;font-size:11px;background:#ffffff;"></div>
  <div style="display:grid;grid-template-columns:minmax(0,1fr) 270px;min-height:{h_px}px;">
    <div data-role="canvas" style="background:radial-gradient(circle at 1px 1px,#e5e7eb 1px,transparent 0);background-size:18px 18px;overflow:hidden;"></div>
    <div data-role="detail" style="border-left:1px solid #e5e7eb;padding:12px;overflow-y:auto;max-height:{h_px}px;font-size:12px;background:#fcfcfd;">
      <div style="color:#6b7280;">Click any node in the graph to inspect its properties, pins, and certified citations.</div>
    </div>
  </div>
</div>
<script>
(function() {{
  const DATA = {payload_json};
  const root = document.getElementById("{widget_id}");
  if (!root) return;
  const canvas = root.querySelector('[data-role="canvas"]');
  const detail = root.querySelector('[data-role="detail"]');
  const legend = root.querySelector('[data-role="legend"]');
  const filterInput = root.querySelector('[data-role="filter"]');
  const esc = s => String(s == null ? "" : s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;").replace(/"/g,"&quot;");
  let activeType = "";
  let selectedId = DATA.center_id || (DATA.nodes[0] ? DATA.nodes[0].id : null);

  function renderLegend() {{
    const chips = ['<button data-t="" style="border:1px solid #d1d5db;border-radius:999px;padding:2px 8px;font-size:11px;cursor:pointer;background:' + (activeType === "" ? "#111827;color:#fff" : "#fff;color:#111827") + '">All</button>'];
    DATA.types.forEach(t => {{
      const col = DATA.type_colors[t] || "#2563eb";
      const on = activeType === t;
      chips.push('<button data-t="' + esc(t) + '" style="display:inline-flex;align-items:center;gap:4px;border:1px solid ' + col + ';border-radius:999px;padding:2px 8px;font-size:11px;cursor:pointer;background:' + (on ? col : "#fff") + ';color:' + (on ? "#fff" : "#111827") + '"><span style="width:7px;height:7px;border-radius:50%;background:' + (on ? "#fff" : col) + '"></span>' + esc(t) + '</button>');
    }});
    legend.innerHTML = chips.join("");
    legend.querySelectorAll("button").forEach(b => b.addEventListener("click", () => {{
      activeType = b.dataset.t;
      renderLegend();
      renderGraph();
    }}));
  }}

  function showDetail(nodeId) {{
    selectedId = nodeId;
    const node = DATA.nodes.find(n => n.id === nodeId);
    if (!node) return;
    const col = DATA.type_colors[node.type] || "#2563eb";
    const inc = DATA.edges.filter(e => e.from === nodeId || e.to === nodeId);
    const propsHtml = Object.entries(node.props || {{}}).map(([k, v]) => {{
      const pinned = node.pinned_props && node.pinned_props[k];
      const vStr = typeof v === "object" ? JSON.stringify(v) : String(v);
      return '<div style="padding:4px 0;border-bottom:1px solid #f1f5f9;"><span style="font-family:ui-monospace,monospace;color:#6b7280;">' + esc(k) + ':</span> ' + esc(vStr) + (pinned ? ' <span style="color:#1d4ed8;font-weight:600;">🔒</span>' : '') + '</div>';
    }}).join("") || '<div style="color:#6b7280;">No properties.</div>';
    const relsHtml = inc.map(e => {{
      const otherId = e.from === nodeId ? e.to : e.from;
      const other = DATA.nodes.find(n => n.id === otherId);
      const dir = e.from === nodeId ? "→" : "←";
      return '<div style="padding:5px 6px;border:1px solid #e5e7eb;border-radius:6px;margin-bottom:5px;background:#fff;"><div><span style="font-family:ui-monospace,monospace;font-size:11px;color:#475569;">' + dir + ' ' + esc(e.type) + '</span>' + (e.certified_by ? ' <span style="color:#059669;font-weight:700;">✓</span>' : '') + '</div><a href="#" data-jump="' + esc(otherId) + '" style="color:#2563eb;text-decoration:none;font-weight:600;">' + esc(other ? other.name : otherId) + '</a></div>';
    }}).join("") || '<div style="color:#6b7280;">No linked edges.</div>';
    detail.innerHTML =
      '<div style="display:flex;gap:5px;align-items:center;flex-wrap:wrap;margin-bottom:6px;"><span style="background:' + col + ';color:#fff;padding:1px 7px;border-radius:999px;font-size:11px;font-weight:600;">' + esc(node.type) + '</span>' + (node.verified ? '<span style="background:#eff6ff;color:#1d4ed8;border:1px solid #bfdbfe;padding:1px 7px;border-radius:999px;font-size:11px;">🛡️ Verified</span>' : '') + '</div>' +
      '<div style="font-weight:700;font-size:13px;margin-bottom:2px;">' + esc(node.name) + '</div>' +
      '<div style="font-family:ui-monospace,monospace;font-size:11px;color:#6b7280;margin-bottom:10px;word-break:break-all;">' + esc(node.id) + '</div>' +
      '<div style="font-size:10px;text-transform:uppercase;letter-spacing:.05em;color:#6b7280;font-weight:700;margin:8px 0 4px;">Properties</div>' + propsHtml +
      '<div style="font-size:10px;text-transform:uppercase;letter-spacing:.05em;color:#6b7280;font-weight:700;margin:10px 0 4px;">Relations (' + inc.length + ')</div>' + relsHtml;
    detail.querySelectorAll("[data-jump]").forEach(a => a.addEventListener("click", ev => {{
      ev.preventDefault();
      showDetail(a.dataset.jump);
      renderGraph();
    }}));
  }}

  function renderGraph() {{
    const q = (filterInput.value || "").trim().toLowerCase();
    const nodes = DATA.nodes.filter(n => {{
      if (activeType && n.type !== activeType) return false;
      if (q && !(n.name + " " + n.type + " " + n.key + " " + n.id).toLowerCase().includes(q)) return false;
      return true;
    }});
    const nodeSet = new Set(nodes.map(n => n.id));
    const edges = DATA.edges.filter(e => nodeSet.has(e.from) && nodeSet.has(e.to));
    if (!nodes.length) {{
      canvas.innerHTML = '<div style="padding:40px;text-align:center;color:#6b7280;font-size:13px;">No matching nodes.</div>';
      return;
    }}
    let W = 860, H = {h_px};
    const pos = {{}};
    let colHeaders = "";
    const center = DATA.center_id && nodeSet.has(DATA.center_id) ? DATA.center_id : null;
    if (center) {{
      const cx = W / 2, cy = H / 2;
      pos[center] = {{ x: cx, y: cy }};
      const others = nodes.filter(n => n.id !== center);
      const r1 = Math.min(W, H) * 0.37;
      others.forEach((n, i) => {{
        const a = (2 * Math.PI * i) / Math.max(others.length, 1) - Math.PI / 2;
        pos[n.id] = {{ x: cx + r1 * 1.18 * Math.cos(a), y: cy + r1 * 0.92 * Math.sin(a) }};
      }});
    }} else {{
      const byType = {{}};
      nodes.forEach(n => {{ (byType[n.type] = byType[n.type] || []).push(n); }});
      const types = Object.keys(byType).sort((a, b) => byType[b].length - byType[a].length || a.localeCompare(b));
      const maxCol = Math.max(...types.map(t => byType[t].length), 1);
      W = Math.max(860, types.length * 205 + 32);
      H = Math.max({h_px}, maxCol * 56 + 76);
      const stepX = (W - 32) / Math.max(types.length, 1);
      types.forEach((t, ci) => {{
        const x = 16 + stepX * (ci + 0.5);
        const col = DATA.type_colors[t] || "#2563eb";
        colHeaders += '<text x="' + x.toFixed(1) + '" y="22" text-anchor="middle" font-size="11" font-weight="700" fill="' + col + '">' + esc(t) + ' (' + byType[t].length + ')</text>';
        const list = byType[t];
        const topPad = 52 + ((maxCol - list.length) * 56) / 2;
        list.forEach((n, ri) => {{ pos[n.id] = {{ x, y: topPad + ri * 56 }}; }});
      }});
    }}

    const edgeSvg = edges.map((e, idx) => {{
      const a = pos[e.from], b = pos[e.to];
      if (!a || !b) return "";
      const dx = b.x - a.x, dy = b.y - a.y, len = Math.hypot(dx, dy) || 1;
      const curve = center ? ((idx % 3) - 1) * 14 : (Math.abs(dx) < 10 ? 40 : ((idx % 3) - 1) * 20);
      const mx = (a.x + b.x) / 2 - (dy / len) * curve;
      const my = (a.y + b.y) / 2 + (dx / len) * curve;
      const tx = b.x - (dx / len) * 28, ty = b.y - (dy / len) * 18;
      const col = e.certified_by ? "#2563eb" : "#cbd5e1";
      const lbl = e.type + (e.certified_by ? " ✓" : "");
      return '<path d="M ' + a.x.toFixed(1) + ' ' + a.y.toFixed(1) + ' Q ' + mx.toFixed(1) + ' ' + my.toFixed(1) + ' ' + tx.toFixed(1) + ' ' + ty.toFixed(1) + '" fill="none" stroke="' + col + '" stroke-width="' + (e.certified_by ? "1.9" : "1.2") + '" marker-end="url(#' + "{widget_id}" + '_arr)"><title>' + esc(lbl + " " + JSON.stringify(e.props || {{}})) + '</title></path>' +
             (center ? '<text x="' + ((a.x + 2 * mx + b.x) / 4).toFixed(1) + '" y="' + (((a.y + 2 * my + b.y) / 4) - 3).toFixed(1) + '" text-anchor="middle" font-size="8.5" font-family="ui-monospace,monospace" fill="#475569">' + esc(lbl) + '</text>' : '');
    }}).join("");

    const nodeSvg = nodes.map(n => {{
      const p = pos[n.id];
      const col = DATA.type_colors[n.type] || "#2563eb";
      const sel = n.id === selectedId;
      const short = (n.key ? n.key + ": " : "") + n.name;
      const label = short.length > 24 ? short.slice(0, 22) + "…" : short;
      const w = Math.max(92, Math.min(180, label.length * 6.4 + 24));
      return '<g data-node="' + esc(n.id) + '" style="cursor:pointer" transform="translate(' + (p.x - w / 2).toFixed(1) + ',' + (p.y - 17).toFixed(1) + ')">' +
        '<rect width="' + w.toFixed(1) + '" height="34" rx="8" fill="' + (sel ? "#eff6ff" : "#ffffff") + '" stroke="' + col + '" stroke-width="' + (sel ? "2.6" : (n.verified ? "2.1" : "1.4")) + '" />' +
        '<circle cx="11" cy="17" r="4" fill="' + col + '" />' +
        '<text x="20" y="14" font-size="10.5" font-weight="700" fill="#111827">' + esc(label) + '</text>' +
        '<text x="20" y="26" font-size="9" fill="#6b7280">' + esc(n.type + (n.verified ? " · 🛡️" : "")) + '</text>' +
        '<title>' + esc(n.type + ": " + n.name) + '</title></g>';
    }}).join("");

    canvas.innerHTML = '<svg viewBox="0 0 ' + W + ' ' + H + '" style="width:100%;height:' + H + 'px;display:block;"><defs><marker id="' + "{widget_id}" + '_arr" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="#64748b"/></marker></defs>' + colHeaders + edgeSvg + nodeSvg + '</svg>';
    canvas.querySelectorAll("[data-node]").forEach(g => g.addEventListener("click", () => {{
      showDetail(g.dataset.node);
      renderGraph();
    }}));
  }}

  filterInput.addEventListener("input", renderGraph);
  renderLegend();
  renderGraph();
  if (selectedId) showDetail(selectedId);
}})();
</script>"""

    if embedded:
        return fragment
    return (
        "<!doctype html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\" />\n"
        "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\" />\n"
        f"<title>{safe_title}</title>\n"
        "<style>body{margin:18px;background:#f8f9fb;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Inter,sans-serif;}</style>\n"
        f"</head>\n<body>\n{fragment}\n</body>\n</html>\n"
    )


def export_graph_html(
    source: Any,
    dest: str | Path,
    *,
    title: str | None = None,
    center_id: str | None = None,
    depth: int = 1,
    type_name: str | None = None,
    limit: int = 60,
    height: int = 620,
) -> str:
    """Write a standalone offline interactive HTML graph snapshot to `dest` and return its path."""
    out_path = Path(dest)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    html_text = render_graph_html(
        source,
        title=title,
        center_id=center_id,
        depth=depth,
        type_name=type_name,
        limit=limit,
        height=height,
        embedded=False,
    )
    out_path.write_text(html_text, encoding="utf-8")
    return str(out_path)


def _safe_id(raw: str, idx: int) -> str:
    clean = "".join(ch if ch.isalnum() else "_" for ch in str(raw))
    return f"n{idx}_{clean[:24]}"


def render_mermaid(
    source: Any,
    *,
    direction: str = "LR",
    center_id: str | None = None,
    depth: int = 1,
    type_name: str | None = None,
    limit: int = 60,
) -> str:
    """Render an OntoLite `KB`, `Neighborhood`, `Retrieval`, or `Subgraph` as a Mermaid flowchart."""
    graph = extract_graph(source, center_id=center_id, depth=depth, type_name=type_name, limit=limit)
    dir_clean = direction if direction in {"LR", "RL", "TB", "TD", "BT"} else "LR"
    lines = [f"flowchart {dir_clean}"]
    id_map: dict[str, str] = {}
    for idx, node in enumerate(graph["nodes"]):
        nid = _safe_id(node["id"], idx)
        id_map[node["id"]] = nid
        label = (f"{node['key']}: " if node.get("key") else "") + node["name"]
        label = label.replace('"', "'")
        badge = " [verified]" if node.get("verified") else ""
        lines.append(f'    {nid}["{node["type"]}: {label}{badge}"]')
    for edge in graph["edges"]:
        src = id_map.get(edge["from"])
        dst = id_map.get(edge["to"])
        if not src or not dst:
            continue
        elabel = edge["type"] + (" ✓" if edge.get("certified_by") else "")
        lines.append(f"    {src} -->|{elabel}| {dst}")
    return "\n".join(lines) + "\n"


def render_dot(
    source: Any,
    *,
    center_id: str | None = None,
    depth: int = 1,
    type_name: str | None = None,
    limit: int = 60,
) -> str:
    """Render an OntoLite `KB`, `Neighborhood`, `Retrieval`, or `Subgraph` as Graphviz DOT."""
    graph = extract_graph(source, center_id=center_id, depth=depth, type_name=type_name, limit=limit)
    colors = graph.get("type_colors") or {}
    lines = ['digraph OntoLite {', '    rankdir="LR";', '    node [shape=box, style="rounded,filled", fillcolor="#ffffff"];']
    id_map: dict[str, str] = {}
    for idx, node in enumerate(graph["nodes"]):
        nid = _safe_id(node["id"], idx)
        id_map[node["id"]] = nid
        col = colors.get(node["type"], "#2563eb")
        label = (f"{node['key']}: " if node.get("key") else "") + node["name"]
        label = label.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'    {nid} [label="{node["type"]}\\n{label}", color="{col}"];')
    for edge in graph["edges"]:
        src = id_map.get(edge["from"])
        dst = id_map.get(edge["to"])
        if not src or not dst:
            continue
        elabel = (edge["type"] + (" ✓" if edge.get("certified_by") else "")).replace('"', '\\"')
        style = ', color="#2563eb", penwidth=1.8' if edge.get("certified_by") else ""
        lines.append(f'    {src} -> {dst} [label="{elabel}"{style}];')
    lines.append("}")
    return "\n".join(lines) + "\n"


__all__ = ["extract_graph", "render_graph_html", "export_graph_html", "render_mermaid", "render_dot"]
