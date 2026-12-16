"""Generate the design diagrams (docs/diagrams/design/*-dark.svg and .html).

The old diagrams were hand-placed SVG with 8 px labels on a ~970 px canvas: unreadable at the width of the docs
column. This script lays each diagram out from its content, so every box is sized to its text, nothing overlaps,
and the text stays readable relative to the canvas. A diagram is a list of rows, each a list of columns of nodes,
with edges, group bands and a legend.

Run: `uv run python docs/diagrams/design/build.py` (writes every diagram next to this file).
"""

import html
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).parent

# --- style ---

PAPER = "#14171c"
INK = "#e4e7ec"
MUTED = "#a3acba"
FAINT = "#6b7482"
SANS = "'Geist', 'Noto Sans', system-ui, sans-serif"
MONO = "'Geist Mono', ui-monospace, monospace"

TITLE_SIZE = 15
LINE_SIZE = 12.5
EDGE_SIZE = 11.5
GROUP_SIZE = 11

PAD = 16  # inside a box
LINE_H = 17
TITLE_H = 20
COL_GAP = 112
ROW_GAP = 18
ROW_BAND_GAP = 54
GROUP_PAD = 18
GROUP_HEADER = 22

STYLES = {
    #            stroke      fill      dash
    "plain": ("#3a4250", "#1c2027", ""),
    "client": ("#3a4250", "#1c2027", ""),
    "api": ("#5b9bff", "#1a2432", ""),
    "worker": ("#7ee787", "#15201a", ""),
    "store": ("#e3b341", "#221d13", ""),
    "model": ("#c297ff", "#1f1a29", ""),
    "external": ("#8b94a3", "#1c2027", "5 4"),
    "isolated": ("#ff7b72", "#241618", "5 4"),
}

LEGEND = [
    ("client", "Client"),
    ("api", "Control plane"),
    ("worker", "Worker"),
    ("store", "Storage"),
    ("model", "Model endpoint"),
    ("external", "Outside service"),
    ("isolated", "Isolated container"),
]


def text_width(text: str, size: float, mono: bool = False) -> float:
    """A conservative estimate: enough that no label outgrows the box it was sized for."""
    return len(text) * size * (0.64 if mono else 0.60)


@dataclass
class Node:
    key: str
    title: str
    lines: list[str] = field(default_factory=list)
    style: str = "plain"

    @property
    def width(self) -> float:
        widest = max([text_width(self.title, TITLE_SIZE)] + [text_width(line, LINE_SIZE) for line in self.lines])
        return round(widest + 2 * PAD)

    @property
    def height(self) -> float:
        return TITLE_H + LINE_H * len(self.lines) + PAD + 6


@dataclass
class Edge:
    src: str
    dst: str
    label: str = ""
    kind: str = "call"  # call | model | return | blocked


@dataclass
class Group:
    title: str
    first: int = 0  # first column of this group's row
    last: int = 0
    row: int = 0


@dataclass
class Row:
    columns: list[list[Node]]


@dataclass
class Diagram:
    name: str
    title: str
    rows: list[Row]
    edges: list[Edge] = field(default_factory=list)
    groups: list[Group] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


# --- layout ---


@dataclass
class Placed:
    node: Node
    x: float
    y: float
    column: int = 0
    row: int = 0

    @property
    def right(self) -> float:
        return self.x + self.node.width

    @property
    def bottom(self) -> float:
        return self.y + self.node.height

    @property
    def cx(self) -> float:
        return self.x + self.node.width / 2

    @property
    def cy(self) -> float:
        return self.y + self.node.height / 2


def _layout_row(columns: list[list[Node]]) -> tuple[list[Placed], float, float]:
    widths = [max((n.width for n in column), default=0) for column in columns]
    heights = [sum(n.height for n in column) + ROW_GAP * (len(column) - 1) for column in columns]
    tallest = max(heights, default=0)
    placed: list[Placed] = []
    x = 0.0
    for index, column in enumerate(columns):
        y = (tallest - heights[index]) / 2
        for node in column:
            placed.append(Placed(node, x + (widths[index] - node.width) / 2, y, index))
            y += node.height + ROW_GAP
        x += widths[index] + COL_GAP
    return placed, x - COL_GAP, tallest


def layout(diagram: Diagram) -> tuple[list[Placed], float, float]:
    placed: list[Placed] = []
    width = 0.0
    offset = 46.0  # room for the first group header
    for index, row in enumerate(diagram.rows):
        row_placed, row_width, row_height = _layout_row(row.columns)
        for p in row_placed:
            placed.append(Placed(p.node, p.x, p.y + offset, p.column, index))
        width = max(width, row_width)
        offset += row_height + ROW_BAND_GAP
    _check(diagram, placed)
    return placed, width, offset - ROW_BAND_GAP


def _check(diagram: Diagram, placed: list[Placed]) -> None:
    """Fail loudly on an overlapping box or an edge to a node that is not there: I cannot see the output."""
    for i, a in enumerate(placed):
        for b in placed[i + 1 :]:
            if a.x < b.right and b.x < a.right and a.y < b.bottom and b.y < a.bottom:
                raise SystemExit(f"{diagram.name}: {a.node.key} overlaps {b.node.key}")
    keys = {p.node.key for p in placed}
    for edge in diagram.edges:
        if edge.src not in keys or edge.dst not in keys:
            raise SystemExit(f"{diagram.name}: edge {edge.src} -> {edge.dst} names a missing node")


# --- drawing ---


def _esc(text: str) -> str:
    return html.escape(text, quote=False)


def _node_svg(node: Placed) -> list[str]:
    stroke, fill, dash = STYLES[node.node.style]
    out = [
        f'<rect x="{node.x:.0f}" y="{node.y:.0f}" width="{node.node.width:.0f}" height="{node.node.height:.0f}" '
        f'rx="7" fill="{fill}" stroke="{stroke}" stroke-width="1.2"'
        + (f' stroke-dasharray="{dash}"' if dash else "")
        + "/>",
        f'<text x="{node.x + PAD:.0f}" y="{node.y + 23:.0f}" fill="{INK}" font-family="{SANS}" '
        f'font-size="{TITLE_SIZE}" font-weight="600">{_esc(node.node.title)}</text>',
    ]
    for n, line in enumerate(node.node.lines):
        out.append(
            f'<text x="{node.x + PAD:.0f}" y="{node.y + TITLE_H + 14 + n * LINE_H:.0f}" fill="{MUTED}" '
            f'font-family="{SANS}" font-size="{LINE_SIZE}">{_esc(line)}</text>'
        )
    return out


EDGE_STYLE = {
    #           stroke      dash  marker
    "call": ("#8b94a3", "", "arrow"),
    "model": ("#c297ff", "", "arrow"),
    "return": ("#8b94a3", "4 4", "arrow"),
    "blocked": ("#ff7b72", "4 3", "arrow-red"),
}


def _edge_svg(edge: Edge, by_key: dict[str, Placed]) -> list[str]:
    src, dst = by_key[edge.src], by_key[edge.dst]
    stroke, dash, marker = EDGE_STYLE[edge.kind]
    if dst.x > src.right:  # to the right
        mid = (src.right + dst.x) / 2
        points = (
            [(src.right, src.cy), (dst.x, dst.cy)]
            if abs(src.cy - dst.cy) < 4
            else [(src.right, src.cy), (mid, src.cy), (mid, dst.cy), (dst.x, dst.cy)]
        )
    elif src.x > dst.right:  # to the left
        mid = (dst.right + src.x) / 2
        points = (
            [(src.x, src.cy), (dst.right, dst.cy)]
            if abs(src.cy - dst.cy) < 4
            else [(src.x, src.cy), (mid, src.cy), (mid, dst.cy), (dst.right, dst.cy)]
        )
    else:  # above or below, roughly one column: an orthogonal Z
        mid = (src.bottom + dst.y) / 2 if dst.y > src.y else (dst.bottom + src.y) / 2
        start = (src.cx, src.bottom) if dst.y > src.y else (src.cx, src.y)
        end = (dst.cx, dst.y) if dst.y > src.y else (dst.cx, dst.bottom)
        points = [start, end] if abs(start[0] - end[0]) < 4 else [start, (start[0], mid), (end[0], mid), end]
    path = "M " + " L ".join(f"{x:.0f} {y:.0f}" for x, y in points)
    out = [
        f'<path d="{path}" fill="none" stroke="{stroke}" stroke-width="1.4"'
        + (f' stroke-dasharray="{dash}"' if dash else "")
        + f' marker-end="url(#{marker})"/>'
    ]
    if edge.label:
        (x1, y1), (x2, y2) = points[0], points[1]
        width = text_width(edge.label, EDGE_SIZE)
        if abs(y1 - y2) < 4:  # a horizontal segment: the label sits above it, at its start
            lx, ly = min(x1, x2) + 8, y1 - 7
        else:  # vertical: to the right of the line
            lx, ly = x1 + 8, max(y1, y2) - 4
        out += [
            f'<rect x="{lx - 3:.0f}" y="{ly - 12:.0f}" width="{width + 6:.0f}" height="16" fill="{PAPER}"/>',
            f'<text x="{lx:.0f}" y="{ly:.0f}" fill="{MUTED}" font-family="{MONO}" '
            f'font-size="{EDGE_SIZE}">{_esc(edge.label)}</text>',
        ]
    return out


def _group_svg(group: Group, placed: list[Placed]) -> list[str]:
    inside = [p for p in placed if p.row == group.row and group.first <= p.column <= group.last]
    if not inside:
        return []
    left = min(p.x for p in inside) - GROUP_PAD
    right = max(p.right for p in inside) + GROUP_PAD
    top = min(p.y for p in inside) - GROUP_PAD - GROUP_HEADER
    bottom = max(p.bottom for p in inside) + GROUP_PAD
    return [
        f'<rect x="{left:.0f}" y="{top:.0f}" width="{right - left:.0f}" height="{bottom - top:.0f}" rx="12" '
        f'fill="none" stroke="#3a4250" stroke-width="1.2" stroke-dasharray="2 5"/>',
        f'<text x="{left + 14:.0f}" y="{top + 16:.0f}" fill="{FAINT}" font-family="{MONO}" '
        f'font-size="{GROUP_SIZE}" letter-spacing="0.14em">{_esc(group.title)}</text>',
    ]


def _legend_svg(y: float, width: float) -> tuple[list[str], float]:
    """The legend, wrapped to the diagram's width; returns (lines, the y after it)."""
    out = []
    x = 0.0
    for style, label in LEGEND:
        item = 23 + text_width(label, LINE_SIZE) + 30
        if x + item > width and x > 0:
            x = 0.0
            y += LINE_H + 8
        stroke, fill, dash = STYLES[style]
        out += [
            f'<rect x="{x:.0f}" y="{y - 10:.0f}" width="16" height="11" rx="2" fill="{fill}" '
            f'stroke="{stroke}" stroke-width="1.2"' + (f' stroke-dasharray="{dash}"' if dash else "") + "/>",
            f'<text x="{x + 23:.0f}" y="{y:.0f}" fill="{MUTED}" font-family="{SANS}" '
            f'font-size="{LINE_SIZE}">{_esc(label)}</text>',
        ]
        x += item
    return out, y


def render(diagram: Diagram) -> tuple[str, str]:
    """(the SVG, the HTML page that shows it)."""
    placed, width, height = layout(diagram)
    by_key = {p.node.key: p for p in placed}
    body = [
        f'<text x="0" y="0" fill="{INK}" font-family="{SANS}" font-size="{TITLE_SIZE}" '
        f'font-weight="600">{_esc(diagram.title)}</text>'
    ]
    body += [line for group in diagram.groups for line in _group_svg(group, placed)]
    body += [line for p in placed for line in _node_svg(p)]
    body += [line for edge in diagram.edges for line in _edge_svg(edge, by_key)]
    legend, y = _legend_svg(height + 30, max(width, 300))
    body += legend
    for n, note in enumerate(diagram.notes):
        body.append(
            f'<text x="0" y="{y + 22 + n * LINE_H:.0f}" fill="{FAINT}" font-family="{SANS}" '
            f'font-size="{LINE_SIZE}">{_esc(note)}</text>'
        )
    height = y + 30 + LINE_H * len(diagram.notes)
    markers = (
        '<marker id="arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" '
        'orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="#8b94a3"/></marker>'
        '<marker id="arrow-red" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" '
        'orient="auto-start-reverse"><path d="M 0 0 L 10 5 L 0 10 z" fill="#ff7b72"/></marker>'
    )
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width + 2:.0f}" height="{height:.0f}" '
        f'viewBox="-1 -20 {width + 2:.0f} {height + 20:.0f}" role="img" aria-label="{_esc(diagram.title)}">\n'
        f"<defs>{markers}</defs>\n"
        f'<rect x="-1" y="-20" width="{width + 2:.0f}" height="{height + 20:.0f}" fill="{PAPER}"/>\n'
        + "\n".join(body)
        + "\n</svg>\n"
    )
    page = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>{_esc(diagram.title)}</title>
<style>
  body {{ background: {PAPER}; margin: 0; padding: 3rem 2rem; display: flex; justify-content: center; }}
  .frame {{ max-width: 1200px; width: 100%; }}
  svg {{ width: 100%; height: auto; }}
</style>
</head>
<body>
<div class="frame">
{svg}
</div>
</body>
</html>
"""
    return svg, page


def write(diagram: Diagram) -> None:
    svg, page = render(diagram)
    (HERE / f"{diagram.name}-dark.svg").write_text(svg, encoding="utf-8")
    (HERE / f"{diagram.name}-dark.html").write_text(page, encoding="utf-8")
    print(f"wrote {diagram.name}-dark.svg ({len(svg)} bytes)")


# --- the diagrams ---


def architecture() -> Diagram:
    return Diagram(
        name="architecture",
        title="How MAEF fits together",
        rows=[
            Row(
                [
                    [Node("client", "Clients", ["maef CLI · TUI", "Claude Code · maef mcp"], "client")],
                    [Node("api", "MAEF API", ["Control plane", "Admission · budgets", "Leases · auth"], "api")],
                    [
                        Node("ledger", "Ledger", ["SQLite or Postgres", "Runs · events · budgets"], "store"),
                        Node("artifacts", "Artifact store", ["Local folder or S3", "Files named by sha256"], "store"),
                        Node("git", "Agent definitions", ["agents/<id>/ in Git", "agent.yaml + instructions"], "store"),
                    ],
                ]
            ),
            Row(
                [
                    [Node("worker", "Worker", ["Agent loop", "Budget guard", "Talks only to the API"], "worker")],
                    [
                        Node(
                            "model", "Model endpoints", ["Ollama · LM Studio", "OpenAI · Anthropic · Bedrock"], "model"
                        ),
                        Node(
                            "sandbox", "Sandbox container", ["run_command · read-only", "no capabilities"], "isolated"
                        ),
                        Node("mcp", "MCP tool containers", ["one per server", "egress proxy · allowlist"], "isolated"),
                    ],
                ]
            ),
        ],
        groups=[Group("CONTROL PLANE", 1, 2, row=0), Group("WORKER MACHINE", 0, 1, row=1)],
        edges=[
            Edge("client", "api", "HTTPS + TOKEN"),
            Edge("api", "ledger", "RUNS · EVENTS"),
            Edge("api", "artifacts", "STORE RESULTS"),
            Edge("api", "git", "PIN VERSION"),
            Edge("worker", "api", "CLAIM · EVENTS"),
            Edge("worker", "model", "HTTPS + KEY", "model"),
            Edge("worker", "sandbox", "NO NETWORK", "blocked"),
            Edge("worker", "mcp", "ALLOWLIST ONLY", "blocked"),
        ],
        notes=["The worker never touches the database: it talks to the API only."],
    )


def code_map() -> Diagram:
    return Diagram(
        name="code-map",
        title="Inside the code",
        rows=[
            Row(
                [
                    [Node("in", "Ways in", ["cli.py · client.py", "gateway.py (maef mcp)"], "client")],
                    [
                        Node(
                            "api",
                            "API process",
                            ["main.py · HTTP routes", "runs.py · admit, cancel", "auth.py · tokens, audit"],
                            "api",
                        )
                    ],
                    [
                        Node("defs", "definitions.py", ["pins agent versions", "git objects + file digests"], "store"),
                        Node(
                            "ledger",
                            "ledger.py",
                            ["the only code that writes SQL", "_sql_sqlite · _sql_postgres"],
                            "store",
                        ),
                        Node(
                            "artifacts", "artifacts.py", ["files named by sha256", "local · artifacts_s3.py"], "store"
                        ),
                    ],
                ]
            ),
            Row(
                [
                    [Node("worker", "worker.py", ["lease loop · heartbeats", "channel.py talks to the API"], "worker")],
                    [
                        Node(
                            "loop",
                            "harness.py",
                            ["agent loop · tool dispatch", "guard.py · budget, cancel"],
                            "worker",
                        ),
                        Node(
                            "adapters", "adapters/", ["OpenAI-compatible · Anthropic", "Bedrock · Jev · Clef"], "model"
                        ),
                        Node("sandbox", "sandbox.py · mcp.py", ["podman / docker CLI", "egress_proxy.py"], "isolated"),
                    ],
                ]
            ),
        ],
        groups=[Group("CONTROL PLANE · API PROCESS", 0, 2, row=0), Group("EXECUTION · WORKER PROCESS", 0, 1, row=1)],
        edges=[
            Edge("in", "api", "HTTP + TOKEN"),
            Edge("api", "defs", "PIN VERSION"),
            Edge("api", "ledger", "RUNS · EVENTS"),
            Edge("api", "artifacts", "RESULT FILES"),
            Edge("worker", "api", "LEASE · EVENTS"),
            Edge("worker", "loop", "STARTS"),
            Edge("loop", "adapters", "MODEL CALLS", "model"),
            Edge("loop", "sandbox", "TOOL CALLS"),
        ],
        notes=["Worker code never imports the ledger."],
    )


def isolation() -> Diagram:
    return Diagram(
        name="isolation",
        title="Sandbox and network",
        rows=[
            Row(
                [
                    [
                        Node("worker", "Worker process", ["runs the agent loop"], "worker"),
                        Node("model", "Model endpoint", ["local or hosted"], "external"),
                    ],
                    [
                        Node(
                            "sandbox",
                            "Sandbox container",
                            ["read-only root", "no capabilities · no network"],
                            "isolated",
                        ),
                        Node("mcp", "MCP server", ["own container"], "isolated"),
                    ],
                    [
                        Node("proxy", "Egress proxy", ["allowed hosts and ports", "public IPs only"], "api"),
                        Node("allowed", "Allowed sites", ["allowlisted hosts"], "external"),
                        Node(
                            "blocked",
                            "Blocked targets",
                            ["LAN / private IPs", "169.254.169.254", "not allowlisted"],
                            "isolated",
                        ),
                    ],
                ]
            )
        ],
        groups=[Group("PRIVATE PER-RUN NETWORK", 1, 2, row=0)],
        edges=[
            Edge("worker", "sandbox", "TOOL CALLS"),
            Edge("worker", "mcp", "STDIO"),
            Edge("worker", "model", "HTTPS", "model"),
            Edge("sandbox", "proxy", "OUTBOUND"),
            Edge("mcp", "proxy", "OUTBOUND"),
            Edge("proxy", "allowed", "ALLOWED"),
            Edge("proxy", "blocked", "BLOCKED", "blocked"),
        ],
        notes=[
            "HTTPS to the model: http only to localhost · no redirects · no metadata addresses.",
            "The proxy is the only exit from the private network.",
        ],
    )


def run_lifecycle() -> Diagram:
    def step(key: str, title: str, line: str, style: str = "plain") -> Node:
        return Node(key, title, [line], style)

    return Diagram(
        name="run-lifecycle",
        title="Run lifecycle",
        rows=[
            Row(
                [
                    [
                        step("start", "START RUN", "client: CLI · TUI · MCP", "client"),
                        step("reserve", "RESERVE TOKENS", "API: worst case"),
                        step("admitted", "ID, ADMITTED", "API: queued"),
                    ],
                    [
                        step("claim", "CLAIM LEASE", "worker", "worker"),
                        step("box", "START BOX", "worker: sandbox"),
                        step("prompt", "PROMPT + TOOLS", "worker → model", "worker"),
                        step("reply", "REPLY / CALLS", "model", "model"),
                        step("tool", "RUN TOOL", "worker → sandbox", "worker"),
                        step("beat", "EVENTS, BEAT", "worker → API", "worker"),
                    ],
                    [
                        step("finish", "FINISH, CHARGE", "worker → API"),
                        step("remove", "REMOVE BOX", "worker"),
                        step("watch", "WATCH, RESULT", "client", "client"),
                    ],
                ]
            )
        ],
        groups=[
            Group("1 · SETUP", 0, 0, row=0),
            Group("2 · EACH TURN, WHILE BUDGET LASTS", 1, 1, row=0),
            Group("3 · FINISH", 2, 2, row=0),
        ],
        edges=[
            Edge("start", "reserve"),
            Edge("reserve", "admitted"),
            Edge("claim", "box"),
            Edge("box", "prompt"),
            Edge("prompt", "reply", "CALL", "model"),
            Edge("reply", "tool", "CALLS", "return"),
            Edge("tool", "beat"),
            Edge("finish", "remove"),
            Edge("remove", "watch"),
        ],
        notes=["A turn is prompt → reply → tool; the loop repeats while the budget lasts."],
    )


def run_states() -> Diagram:
    return Diagram(
        name="run-states",
        title="Run states",
        rows=[
            Row(
                [
                    [
                        Node("admitted", "admitted", ["tokens reserved"], "api"),
                        Node("leased", "leased", ["60 s lease held"], "api"),
                        Node("running", "running", ["agent loop active"], "worker"),
                    ],
                    [
                        Node("cancelled", "cancelled", ["stopped on request"], "plain"),
                        Node("failed", "failed", ["budget · error · lost"], "isolated"),
                        Node("succeeded", "succeeded", ["reason: completed"], "worker"),
                    ],
                ]
            ),
            Row(
                [
                    [
                        Node(
                            "reasons",
                            "failed carries a reason",
                            [
                                "tokens_exhausted · turns_exhausted · duration_exhausted",
                                "output_truncated · model_error:… · worker_lost",
                            ],
                            "plain",
                        )
                    ]
                ]
            ),
        ],
        groups=[Group("PRIMARY PHASES", 0, 0, row=0), Group("TERMINAL OUTCOMES", 1, 1, row=0)],
        edges=[
            Edge("admitted", "leased", "worker claims"),
            Edge("leased", "running", "worker starts"),
            Edge("admitted", "cancelled", "cancel queued"),
            Edge("leased", "failed", "worker lost"),
            Edge("running", "failed", "budget · error"),
            Edge("running", "succeeded"),
            Edge("running", "cancelled", "cancel"),
            Edge("failed", "reasons"),
        ],
        notes=["Runs only move forward. A late report from a lost worker is rejected (fenced leases)."],
    )


def token_budget() -> Diagram:
    return Diagram(
        name="token-budget",
        title="Token budget",
        rows=[
            Row(
                [
                    [Node("request", "Run requested", ["token, turn, time limits"], "client")],
                    [Node("cap", "ACCOUNT CAP", ["covers the worst case?"], "api")],
                    [
                        Node("reserve", "Reserve worst case", ["capped at max_tokens"], "store"),
                        Node("refused", "Refused", ["insufficient_budget"], "isolated"),
                    ],
                ]
            ),
            Row(
                [
                    [
                        Node("guard", "BUDGET GUARD", ["turns, time, tokens left?"], "api"),
                        Node("stop", "Stop the run", ["tokens / turns / duration"], "isolated"),
                    ],
                    [Node("call", "Model call", ["input incl. cached", "output"], "model")],
                    [
                        Node("settle", "Settle", ["charge max(reported,", "recorded)"], "store"),
                        Node("ends", "RUN ENDS", ["unused tokens go back"], "plain"),
                    ],
                ]
            ),
        ],
        edges=[
            Edge("request", "cap"),
            Edge("cap", "reserve", "YES"),
            Edge("cap", "refused", "NO"),
            Edge("reserve", "guard"),
            Edge("guard", "call", "YES"),
            Edge("guard", "stop", "NO"),
            Edge("call", "settle"),
            Edge("call", "guard", "NEXT CALL", "return"),
            Edge("settle", "ends"),
        ],
        notes=["Cached tokens still count as input: budgets never undercount."],
    )


DIAGRAMS = [architecture, code_map, isolation, run_lifecycle, run_states, token_budget]


if __name__ == "__main__":
    for make in DIAGRAMS:
        write(make())
