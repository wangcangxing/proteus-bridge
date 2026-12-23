"""Orthogonal maze router: emit real Proteus wires that the native codec accepts.

The native writer is deliberately strict.  ``wire_codec.wire_record`` rejects
fewer than two points, non-orthogonal or zero-length segments, repeated
vertices and fold-backs; ``wire_codec._junction_records`` additionally rejects
overlapping branch wires, a junction whose degree is not 2..4, and a link set
that is not a tree.  A router that merely "looks right" in a picture is
worthless here: it has to satisfy every one of those invariants or the file
cannot be written at all.  This module is that router.

Three layers
------------
``route_two``   one wire between two pin tips, with both exit directions obeyed.
                A* over a lattice of nodes (a "maze router"): cost is one unit
                per lattice step plus a small bend penalty, so the shortest path
                wins and, among equally short paths, the straightest one does.
``route_net``   a net of two or more pins.  Pins are routed to their own landing
                points on a shared vertical trunk and the landings are chained.
                That is exactly the layout ``Circuit.connect_net`` re-derives
                from the branch tails, so the geometry survives the round trip
                through the codec.
``plan``        a whole design: per net it picks wire / trunk / label / none,
                keeps other parts and already-routed wires out of the way, and
                reports the strategy and length of every net so the result is
                auditable rather than merely plausible.

Units and the lattice
---------------------
Native units are ``100000`` per millimetre; one 0.1" grid step is ``254000``
(:data:`design.GRID`).  Y grows upwards.  Pin tips come from ``Circuit.pins()``
and are used verbatim -- never recomputed.

Almost every Proteus pin sits on the 0.1" lattice, but some symbols do not:
``BUTTON`` places its pins on half steps.  A single route therefore uses a
lattice of pitch ``gcd(GRID, dx, dy)`` between the two tips, which is ``GRID``
whenever both tips are on the standard grid -- the normal case, and then every
interior vertex is an exact multiple of ``GRID``.  When a symbol genuinely sits
on half steps the pitch drops to half a step rather than refusing to route, and
the first and last points of the polyline are the pin tips themselves.

Why wires are keepout *edges*, not keepout *boxes*
--------------------------------------------------
A rectangle cannot represent a wire: a 0.1" grid maze samples only lattice
nodes, and a wire running between two lattice columns passes straight through
the interior of any thin box drawn around it without touching a node.  So the
finished wires of earlier nets are converted, for the lattice actually in use,
into banned lattice vertices and banned lattice edges.  That catches all three
ways two wires can meet -- sharing a span, crossing, and a T contact -- which
is what a real sheet needs: Proteus joins wires that touch, so any contact
between two different nets is a short circuit.

Python standard library only.
"""
import argparse
import heapq
import json
import math
import sys
import time
from pathlib import Path

try:  # the package directory is normally on sys.path when this module is imported
    from design import GRID
except ImportError:  # pragma: no cover - keep the module importable standalone
    GRID = 254000


class RoutingError(ValueError):
    """No orthogonal route satisfies the pin directions and the obstacles."""


#: The four axis-aligned unit directions, ordered so that ``index ^ 1`` reverses.
DIRECTIONS = ((1, 0), (-1, 0), (0, 1), (0, -1))
_DIR_INDEX = {direction: index for index, direction in enumerate(DIRECTIONS)}

#: Cost of one lattice step, in units of "one bend".  Chosen so that one extra
#: step always outweighs any number of bends over the same span: length is the
#: primary objective and bend count only breaks ties.
_LEN_UNIT = 8192

#: Hard ceiling on A* expansions for one route.  Shared across the stub-length
#: attempts and the trunk candidates of one net, so an unreachable net fails
#: after bounded work rather than exploring the whole sheet per candidate.
DEFAULT_MAX_EXPANSIONS = 120_000

#: How far beyond the two endpoints a route may wander, in grid steps.
DEFAULT_MARGIN_STEPS = 24

#: How far apart two branch landings on one trunk are, in grid steps.
TRUNK_SPACING_STEPS = 1


# ---------------------------------------------------------------------------
# validation helpers
# ---------------------------------------------------------------------------
def _need(condition, message):
    if not condition:
        raise RoutingError(message)


def _point(value, where):
    """Coerce a coordinate to a pair of ints."""
    try:
        x, y = value
    except (TypeError, ValueError):
        raise RoutingError(f"{where}: expected a two-element coordinate, got {value!r}") from None
    _need(isinstance(x, int) and not isinstance(x, bool)
          and isinstance(y, int) and not isinstance(y, bool),
          f"{where}: coordinates must be integers, got {value!r}")
    return int(x), int(y)


def _unit_direction(value, where):
    """Coerce an exit direction to one of :data:`DIRECTIONS`."""
    try:
        direction = (int(value[0]), int(value[1]))
    except (TypeError, ValueError, IndexError):
        raise RoutingError(f"{where}: expected a unit direction, got {value!r}") from None
    _need(direction in _DIR_INDEX,
          f"{where}: {direction!r} is not an orthogonal unit direction")
    return direction


def _box(value, where="box"):
    """Normalise a rectangle to ``(x0, y0, x1, y1)`` with ``x0 <= x1``, ``y0 <= y1``."""
    try:
        x0, y0, x1, y1 = value
    except (TypeError, ValueError):
        raise RoutingError(f"{where}: expected (x0, y0, x1, y1), got {value!r}") from None
    _need(all(isinstance(v, int) and not isinstance(v, bool) for v in (x0, y0, x1, y1)),
          f"{where}: box coordinates must be integers, got {value!r}")
    return (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))


def _direction(a, b):
    """The signed unit direction from ``a`` to ``b`` (zero components are 0)."""
    return ((b[0] > a[0]) - (b[0] < a[0]), (b[1] > a[1]) - (b[1] < a[1]))


def _ceil_div(value, divisor):
    return -((-value) // divisor)


# ---------------------------------------------------------------------------
# geometry helpers (public)
# ---------------------------------------------------------------------------
def inflate(box, margin):
    """Grow a rectangle by ``margin`` on every side."""
    _need(isinstance(margin, int) and not isinstance(margin, bool) and margin >= 0,
          f"margin must be a non-negative integer, got {margin!r}")
    x0, y0, x1, y1 = _box(box)
    return (x0 - margin, y0 - margin, x1 + margin, y1 + margin)


def segments(path):
    """Every consecutive pair of points in ``path``, as ``(a, b)`` tuples."""
    points = [tuple(point) for point in path]
    return list(zip(points, points[1:]))


def segment_hits_box(a, b, box):
    """True when the axis-aligned segment ``a``-``b`` enters the open rectangle.

    A segment that runs along an edge or merely stops on it does *not* hit the
    box.  That open-interior rule is what lets a wire hug a clearance rectangle
    instead of being pushed an extra step away from it.
    """
    x0, y0, x1, y1 = _box(box)
    if a[1] == b[1]:
        if not y0 < a[1] < y1:
            return False
        low, high = (a[0], b[0]) if a[0] <= b[0] else (b[0], a[0])
        return high > x0 and low < x1
    if a[0] == b[0]:
        if not x0 < a[0] < x1:
            return False
        low, high = (a[1], b[1]) if a[1] <= b[1] else (b[1], a[1])
        return high > y0 and low < y1
    raise RoutingError(f"segment_hits_box: {(a, b)!r} is not axis-aligned")


def _on_segment_interior(point, a, b):
    """True when ``point`` lies strictly between ``a`` and ``b`` on their line."""
    if a[1] == b[1] == point[1]:
        low, high = (a[0], b[0]) if a[0] <= b[0] else (b[0], a[0])
        return low < point[0] < high
    if a[0] == b[0] == point[0]:
        low, high = (a[1], b[1]) if a[1] <= b[1] else (b[1], a[1])
        return low < point[1] < high
    return False


def paths_overlap(path_a, path_b, *, shared_endpoints=()):
    """True when two wires may not coexist.

    Two rules are applied, and both are needed:

    * **shared span** -- the rule ``wire_codec._overlap`` enforces, because
      Proteus has no way to express two wires lying on one segment;
    * **T contact** -- a vertex of one path landing in the *interior* of a
      segment of the other.  On a real sheet that is a junction point, which is
      legal between branches of one net and never between two different nets.

    ``shared_endpoints`` lists points that are explicitly allowed to coincide.
    Paths that merely meet end to end share no segment and are not reported.
    """
    allowed = {tuple(point) for point in shared_endpoints}
    first, second = segments(path_a), segments(path_b)
    for a, b in first:
        for c, d in second:
            if a[1] == b[1] == c[1] == d[1]:
                if (max(min(a[0], b[0]), min(c[0], d[0]))
                        < min(max(a[0], b[0]), max(c[0], d[0]))):
                    return True
            elif a[0] == b[0] == c[0] == d[0]:
                if (max(min(a[1], b[1]), min(c[1], d[1]))
                        < min(max(a[1], b[1]), max(c[1], d[1]))):
                    return True
    for point in (tuple(p) for p in path_a):
        if point not in allowed and any(_on_segment_interior(point, c, d) for c, d in second):
            return True
    for point in (tuple(p) for p in path_b):
        if point not in allowed and any(_on_segment_interior(point, c, d) for c, d in first):
            return True
    return False


def polylines_touch(path_a, path_b, *, shared_endpoints=()):
    """True when the two polylines share *any* point other than the allowed ones.

    This is stricter than :func:`paths_overlap`: it also reports a plain
    crossing.  Two wires of one net that cross would become a fifth-degree
    junction, and two wires of different nets that cross are a short circuit, so
    the router treats every contact as a conflict.

    Two segments that meet only at a point listed in ``shared_endpoints`` (a pin
    tip, or a branch landing on its own junction) are not a conflict; that is
    exactly how a legal junction is built.
    """
    allowed = {tuple(point) for point in shared_endpoints}
    for a, b in segments(path_a):
        for c, d in segments(path_b):
            contact = _segment_contact(a, b, c, d)
            if contact is None:
                continue
            kind, points = contact
            if kind == "point" and points in allowed:
                continue
            return True
    return False


def _segment_contact(a, b, c, d):
    """Intersection of two axis-aligned segments.

    Returns ``None`` for no intersection, ``("point", p)`` for a single point and
    ``("span", (lo, hi))`` for a shared stretch.
    """
    if a[1] == b[1] and c[1] == d[1]:                 # both horizontal
        if a[1] != c[1]:
            return None
        low = max(min(a[0], b[0]), min(c[0], d[0]))
        high = min(max(a[0], b[0]), max(c[0], d[0]))
        if low > high:
            return None
        return ("point", (low, a[1])) if low == high else ("span", (low, high))
    if a[0] == b[0] and c[0] == d[0]:                 # both vertical
        if a[0] != c[0]:
            return None
        low = max(min(a[1], b[1]), min(c[1], d[1]))
        high = min(max(a[1], b[1]), max(c[1], d[1]))
        if low > high:
            return None
        return ("point", (a[0], low)) if low == high else ("span", (low, high))
    if a[1] == b[1]:                                  # a horizontal, c vertical
        x, y = c[0], a[1]
        if not (min(a[0], b[0]) <= x <= max(a[0], b[0])
                and min(c[1], d[1]) <= y <= max(c[1], d[1])):
            return None
        return ("point", (x, y))
    if a[0] == b[0]:                                  # a vertical, c horizontal
        x, y = a[0], c[1]
        if not (min(a[1], b[1]) <= y <= max(a[1], b[1])
                and min(c[0], d[0]) <= x <= max(c[0], d[0])):
            return None
        return ("point", (x, y))
    raise RoutingError(f"_segment_contact: non-orthogonal segment {a},{b} or {c},{d}")


def polyline_length(path):
    """Total Manhattan length of a polyline, in native units."""
    return sum(abs(b[0] - a[0]) + abs(b[1] - a[1]) for a, b in segments(path))


def simplify(path):
    """Drop duplicate and collinear vertices, mirroring ``wire_codec._clean``.

    The semantics are copied deliberately rather than imported: the writer's
    normaliser is the contract, so a path this function leaves alone is a path
    the writer accepts unchanged.
    """
    result = []
    for point in path:
        point = (int(point[0]), int(point[1]))
        if not result or point != result[-1]:
            while (len(result) >= 2
                   and _direction(result[-2], result[-1]) == _direction(result[-1], point)):
                result.pop()
            result.append(point)
    return result


def path_bends(path):
    """Number of direction changes along a polyline."""
    points = [tuple(point) for point in path]
    return sum(1 for a, b, c in zip(points, points[1:], points[2:])
               if _direction(a, b) != _direction(b, c))


def segment_box(a, b):
    """A zero-thickness rectangle covering one axis-aligned segment."""
    return (min(a[0], b[0]), min(a[1], b[1]), max(a[0], b[0]), max(a[1], b[1]))


# ---------------------------------------------------------------------------
# lattice bookkeeping
# ---------------------------------------------------------------------------
def lattice_pitch(start, end, grid):
    """Pitch of the finest lattice that holds both pin tips.

    Every interior vertex of a route must be congruent to the tips, so the pitch
    divides both ``grid`` and the offset between the tips.  On-grid pins
    therefore get exactly ``grid`` -- one 0.1" step -- and half-step symbols get
    ``grid / 2``.
    """
    pitch = math.gcd(grid, math.gcd(abs(end[0] - start[0]), abs(end[1] - start[1])))
    _need(pitch > 0, "degenerate routing lattice")
    _need(grid % pitch == 0, "the routing lattice does not divide the grid")
    _need(pitch * 4 >= grid,
          f"pin tips {start} and {end} are {pitch} native units apart on a lattice far "
          f"finer than the {grid}-unit grid; move the parts onto a common grid")
    return pitch


def _stub_lengths(pitch):
    """Candidate stub lengths, in lattice steps, shortest first."""
    return [(1, 1), (2, 1), (1, 2), (2, 2), (3, 3), (4, 4)]


def _cell_rect(box, ox, oy, pitch):
    """Inclusive cell rectangle of the lattice nodes strictly inside ``box``."""
    x0, y0, x1, y1 = box
    return ((x0 - ox) // pitch + 1, _ceil_div(x1 - ox, pitch) - 1,
            (y0 - oy) // pitch + 1, _ceil_div(y1 - oy, pitch) - 1)


def _keepout_lattice(paths, ox, oy, pitch, imin, imax, jmin, jmax):
    """Convert finished wires into banned lattice vertices and banned edges.

    For the lattice ``(ox, oy, pitch)`` in use, every lattice point and every
    lattice edge that a keepout wire occupies (or that would cross one) is
    returned.  Encoding the wires this way is exact: a rectangle cannot express
    a wire that runs between two lattice columns, but an edge set can.
    """
    vertices, edges = set(), set()

    def clip(values, low, high):
        return [value for value in values if low <= value <= high]

    for path in paths:
        for a, b in segments(path):
            if a[1] == b[1]:                       # horizontal keepout segment
                y = a[1]
                low, high = (a[0], b[0]) if a[0] <= b[0] else (b[0], a[0])
                columns = clip(range(_ceil_div(low - ox, pitch), (high - ox) // pitch + 1),
                               imin, imax)
                if (y - oy) % pitch == 0:          # collinear with a lattice row
                    row = (y - oy) // pitch
                    if jmin <= row <= jmax:
                        vertices.update((i, row) for i in columns)
                        edges.update(("h", i, row) for i in columns if i < imax)
                else:                              # vertical lattice edges cross it
                    row = (y - oy) // pitch
                    if jmin <= row <= jmax:
                        edges.update(("v", i, row) for i in columns)
            else:                                  # vertical keepout segment
                x = a[0]
                low, high = (a[1], b[1]) if a[1] <= b[1] else (b[1], a[1])
                rows = clip(range(_ceil_div(low - oy, pitch), (high - oy) // pitch + 1),
                            jmin, jmax)
                if (x - ox) % pitch == 0:          # collinear with a lattice column
                    column = (x - ox) // pitch
                    if imin <= column <= imax:
                        vertices.update((column, j) for j in rows)
                        edges.update(("v", column, j) for j in rows if j < jmax)
                else:                              # horizontal lattice edges cross it
                    column = (x - ox) // pitch
                    if imin <= column <= imax:
                        edges.update(("h", column, j) for j in rows)
    return vertices, edges


def _edge_key(i, j, ni, nj):
    """Canonical key for the lattice edge between two adjacent nodes."""
    if ni == i + 1:
        return ("h", i, j)
    if ni == i - 1:
        return ("h", ni, j)
    if nj == j + 1:
        return ("v", i, j)
    return ("v", i, nj)


# ---------------------------------------------------------------------------
# A* over the lattice
# ---------------------------------------------------------------------------
def _maze_search(start_cell, start_dir_index, goal_cell, forbidden_arrival,
                 banned_vertices, banned_edges, blocked, imin, imax, jmin, jmax,
                 budget):
    """A* from one lattice cell to another.

    The search state is ``(cell, arrival direction)`` so that a bend can be
    charged, which is what makes "shortest, then straightest" expressible as one
    scalar cost: ``cost = steps * _LEN_UNIT + bends``.

    The start cell is entered travelling along ``start_dir``; reversing there
    would fold the wire back over itself and is refused.  The goal must not be
    entered travelling along ``forbidden_arrival`` for the same reason.

    ``budget`` is a one-element list holding the number of expansions still
    allowed for the whole route.  It is shared across the stub-length attempts
    and across the trunk candidates, so an unreachable net fails after a bounded
    amount of work instead of exploring every cell of a large sheet.

    Returns ``(cells, exhausted)``; ``cells`` is ``None`` when the goal is
    unreachable or the budget ran out, and ``exhausted`` says which.
    """
    width, height = imax - imin + 1, jmax - jmin + 1
    if width <= 0 or height <= 0:
        return None, False
    gi, gj = goal_cell
    if not (imin <= gi <= imax and jmin <= gj <= jmax):
        return None, False
    si, sj = start_cell
    dx = tuple(d[0] for d in DIRECTIONS)
    dy = tuple(d[1] for d in DIRECTIONS)
    infinity = 1 << 62
    best = [infinity] * (width * height * 4)
    previous = [-1] * (width * height * 4)
    start_index = ((si - imin) * height + (sj - jmin)) * 4 + start_dir_index
    best[start_index] = 0
    heap = [((abs(si - gi) + abs(sj - gj)) * _LEN_UNIT, 0, start_index)]
    push, pop = heapq.heappush, heapq.heappop
    reverse_start = start_dir_index ^ 1
    expansions = 0
    while heap:
        _, cost, index = pop(heap)
        if cost != best[index]:
            continue
        expansions += 1
        if expansions > budget[0]:
            budget[0] = 0
            return None, True
        cell, direction = divmod(index, 4)
        i, j = divmod(cell, height)
        i += imin
        j += jmin
        if i == gi and j == gj and direction != forbidden_arrival:
            budget[0] -= expansions
            cells = []
            while index != -1:
                cell, _ = divmod(index, 4)
                ci, cj = divmod(cell, height)
                cells.append((ci + imin, cj + jmin))
                index = previous[index]
            cells.reverse()
            return cells, False
        reverse = direction ^ 1
        at_start = i == si and j == sj
        for step in range(4):
            if step == reverse:
                continue
            if at_start and step == reverse_start:
                continue
            ni, nj = i + dx[step], j + dy[step]
            if ni < imin or ni > imax or nj < jmin or nj > jmax:
                continue
            flat = (ni - imin) * height + (nj - jmin)
            if blocked[flat]:
                continue
            if banned_vertices and (ni, nj) in banned_vertices:
                continue
            if banned_edges:
                # Inline the canonical edge key: this is the innermost loop, and
                # a function call here dominates the search on a large sheet.
                if ni == i + 1:
                    key = ("h", i, j)
                elif ni == i - 1:
                    key = ("h", ni, j)
                elif nj == j + 1:
                    key = ("v", i, j)
                else:
                    key = ("v", i, nj)
                if key in banned_edges:
                    continue
            new_cost = cost + _LEN_UNIT + (0 if step == direction else 1)
            new_index = flat * 4 + step
            if new_cost < best[new_index]:
                best[new_index] = new_cost
                previous[new_index] = index
                push(heap, (new_cost + (abs(ni - gi) + abs(nj - gj)) * _LEN_UNIT,
                            new_cost, new_index))
    budget[0] -= expansions
    return None, budget[0] <= 0


def _validate_path(path, start, start_dir, end, end_dir, obstacles, keepouts, allowed,
                   exempt=()):
    """Return ``None`` when ``path`` is a legal wire, else a reason string.

    ``exempt`` lists obstacle rectangles a segment may pass through *only* for
    the length of a pin's mandatory exit stub.  A pin tip is by definition on
    the symbol's boundary, and a caller's box may include the label text, which
    reaches past that boundary -- so the stub is exempted rather than the box
    being trimmed.  Everything past the stub is still checked.
    """
    if len(path) < 2:
        return "a wire needs at least two points"
    if tuple(path[0]) != start:
        return "the wire does not start at the first pin tip"
    if tuple(path[-1]) != end:
        return "the wire does not end at the second pin tip"
    for a, b in segments(path):
        if a == b:
            return "zero-length segment"
        if a[0] != b[0] and a[1] != b[1]:
            return "non-orthogonal segment"
    if len({tuple(point) for point in path}) != len(path):
        return "repeated wire vertex"
    for a, b, c in zip(path, path[1:], path[2:]):
        if (b[0] - a[0]) * (c[0] - b[0]) + (b[1] - a[1]) * (c[1] - b[1]) < 0:
            return "the wire folds back over itself"
    if _direction(path[0], path[1]) != start_dir:
        return "the wire does not leave along the first pin's exit direction"
    if _direction(path[-1], path[-2]) != end_dir:
        return "the wire does not arrive along the second pin's exit direction"
    exempt_boxes = list(exempt)
    for index, (a, b) in enumerate(segments(path)):
        first_stub = index == 0
        last_stub = index == len(path) - 2
        for box in obstacles:
            if not segment_hits_box(a, b, box):
                continue
            if first_stub and box in exempt_boxes:
                continue
            if last_stub and box in exempt_boxes:
                continue
            return f"segment {a}->{b} passes through an obstacle {box}"
    for other in keepouts:
        if polylines_touch(path, other, shared_endpoints=allowed):
            return "the wire touches an already-routed wire"
    return None


def _clear_stub(blocked, width, height, imin, jmin, ox, oy, pitch, a, b):
    """Unblock the lattice cells along a pin's mandatory exit stub.

    The stub runs from the pin tip outwards along the pin's own exit direction.
    It is always legal geometry: it starts on the symbol's boundary and leaves,
    so no symbol can contain it.  A caller's obstacle box may still cover it --
    a box that includes the part's label text reaches past the pin tips -- and
    the router must not let that box trap the pin.  Everything past the stub is
    checked normally.
    """
    ax, ay = (a[0] - ox) // pitch, (a[1] - oy) // pitch
    bx, by = (b[0] - ox) // pitch, (b[1] - oy) // pitch
    for i in range(min(ax, bx), max(ax, bx) + 1):
        if not imin <= i < imin + width:
            continue
        for j in range(min(ay, by), max(ay, by) + 1):
            if not jmin <= j < jmin + height:
                continue
            blocked[(i - imin) * height + (j - jmin)] = 0


def _route(start, start_dir, end, end_dir, obstacles, keepouts, allowed,
           grid, clearance, bounds, exempt=(), budget=None):
    """The real router; :func:`route_two` is the public two-pin form of it.

    ``exempt`` names obstacle rectangles whose interior a pin's own exit stub is
    allowed to cross.  Callers pass the boxes of the parts that own the two pins,
    because a box that includes a part's label text can contain the pin tip; the
    stub is legal regardless, so it is exempted while everything after it is
    still checked.
    """
    start = _point(start, "start")
    end = _point(end, "end")
    start_dir = _unit_direction(start_dir, "start_dir")
    end_dir = _unit_direction(end_dir, "end_dir")
    _need(isinstance(grid, int) and not isinstance(grid, bool) and grid > 0,
          f"grid must be a positive integer, got {grid!r}")
    _need(isinstance(clearance, int) and not isinstance(clearance, bool) and clearance >= 0,
          f"clearance must be a non-negative integer, got {clearance!r}")
    _need(start != end, f"cannot route between identical points {start!r}")
    inflated = [inflate(_box(box, "obstacle"), clearance) for box in obstacles]
    keepouts = [simplify(path) for path in keepouts]
    allowed = {tuple(point) for point in allowed}
    exempt_boxes = {inflate(_box(box, "obstacle"), clearance) for box in exempt}

    arrive = (-end_dir[0], -end_dir[1])
    if start_dir == arrive and _direction(start, end) == start_dir:
        direct = [start, end]
        if _validate_path(direct, start, start_dir, end, end_dir,
                          inflated, keepouts, allowed, exempt_boxes) is None:
            return direct

    pitch = lattice_pitch(start, end, grid)
    ox, oy = start[0] % pitch, start[1] % pitch
    if bounds is not None:
        x0, y0, x1, y1 = _box(bounds, "bounds")
    else:
        margin = DEFAULT_MARGIN_STEPS * grid
        x0, x1 = min(start[0], end[0]) - margin, max(start[0], end[0]) + margin
        y0, y1 = min(start[1], end[1]) - margin, max(start[1], end[1]) + margin
    forbidden_arrival = _DIR_INDEX[end_dir]
    goal_vertex = ((end[0] - ox) // pitch, (end[1] - oy) // pitch)
    reason = "no orthogonal path was found"
    if budget is None:
        budget = [DEFAULT_MAX_EXPANSIONS]
    for steps_in, steps_out in _stub_lengths(pitch):
        if budget[0] <= 0:
            reason = f"gave up after {DEFAULT_MAX_EXPANSIONS} expansions"
            break
        lead_in, lead_out = steps_in * pitch, steps_out * pitch
        first = (start[0] + start_dir[0] * lead_in, start[1] + start_dir[1] * lead_in)
        last = (end[0] + end_dir[0] * lead_out, end[1] + end_dir[1] * lead_out)
        # ``bounds`` is a hard clip: the search never leaves it, so a caller can
        # confine a route to a page.  The endpoints themselves are always
        # included, otherwise no route could ever start or finish.
        imin = _ceil_div(min(x0, start[0], end[0]) - ox, pitch)
        imax = (max(x1, start[0], end[0]) - ox) // pitch
        jmin = _ceil_div(min(y0, start[1], end[1]) - oy, pitch)
        jmax = (max(y1, start[1], end[1]) - oy) // pitch
        if bounds is not None:
            # A stub that pokes outside the page cannot be drawn, so this attempt
            # is impossible rather than merely clipped.
            if not all(x0 <= point[0] <= x1 and y0 <= point[1] <= y1
                       for point in (first, last)):
                reason = f"the {steps_in}/{steps_out}-step stub leaves the bounds {bounds}"
                continue
        else:
            imin = _ceil_div(min(x0, first[0], last[0]) - ox, pitch)
            imax = (max(x1, first[0], last[0]) - ox) // pitch
            jmin = _ceil_div(min(y0, first[1], last[1]) - oy, pitch)
            jmax = (max(y1, first[1], last[1]) - oy) // pitch
        width, height = imax - imin + 1, jmax - jmin + 1
        if width <= 0 or height <= 0:
            reason = "the routing area is empty"
            continue
        blocked = bytearray(width * height)
        for box in inflated:
            ci0, ci1, cj0, cj1 = _cell_rect(box, ox, oy, pitch)
            if ci1 < ci0 or cj1 < cj0:
                continue
            for i in range(max(ci0, imin), min(ci1, imax) + 1):
                base = (i - imin) * height
                for j in range(max(cj0, jmin), min(cj1, jmax) + 1):
                    blocked[base + j - jmin] = 1
        banned_vertices, banned_edges = _keepout_lattice(
            keepouts, ox, oy, pitch, imin, imax, jmin, jmax)
        banned_vertices -= allowed
        banned_vertices.discard(goal_vertex)
        start_cell = ((first[0] - ox) // pitch, (first[1] - oy) // pitch)
        goal_cell = ((last[0] - ox) // pitch, (last[1] - oy) // pitch)
        for cell in (start_cell, goal_cell):  # a tip may sit inside its own clearance
            if imin <= cell[0] <= imax and jmin <= cell[1] <= jmax:
                blocked[(cell[0] - imin) * height + (cell[1] - jmin)] = 0
        # The mandatory stubs are legal geometry even when an obstacle box covers
        # them, so carve both out of the blocked set before searching.
        _clear_stub(blocked, width, height, imin, jmin, ox, oy, pitch, start, first)
        _clear_stub(blocked, width, height, imin, jmin, ox, oy, pitch, end, last)
        banned_vertices.discard(start_cell)
        banned_vertices.discard(goal_cell)
        if start_cell == goal_cell:
            cells = [start_cell]
        else:
            cells, exhausted = _maze_search(
                start_cell, _DIR_INDEX[start_dir], goal_cell, forbidden_arrival,
                banned_vertices, banned_edges, blocked,
                imin, imax, jmin, jmax, budget)
            if cells is None:
                reason = ("gave up after the expansion budget was spent"
                          if exhausted else "no path exists inside the search area")
                continue
        path = simplify([start] + [(ox + i * pitch, oy + j * pitch) for i, j in cells] + [end])
        problem = _validate_path(path, start, start_dir, end, end_dir,
                                 inflated, keepouts, allowed, exempt_boxes)
        if problem is None:
            return path
        reason = problem
    raise RoutingError(
        f"cannot route {start}->{end} ({start_dir}->{end_dir}) within "
        f"{bounds if bounds is not None else 'the default search area'}: {reason}")


# ---------------------------------------------------------------------------
# route_two
# ---------------------------------------------------------------------------
def route_two(start, start_dir, end, end_dir, obstacles=(), *, grid=GRID,
              clearance=GRID, bounds=None, own_boxes=()):
    """Route one orthogonal wire between two pin tips.

    ``start_dir`` is the first pin's outward exit direction: the first segment
    must travel along it.  ``end_dir`` is the second pin's outward exit
    direction: the segment *before* the last one must travel along ``-end_dir``,
    so the wire approaches that pin from the side its lead points at.  That is
    the rule ``wire_codec._route`` and ``_junction_records`` both enforce.

    ``obstacles`` are ``(x0, y0, x1, y1)`` rectangles; each is inflated by
    ``clearance`` and no segment may enter its interior.  ``bounds`` optionally
    clips the search area; without it the area is the tips' bounding box grown
    by :data:`DEFAULT_MARGIN_STEPS` grid steps.

    ``own_boxes`` are the obstacle rectangles of the two parts that own the pins.
    A pin's mandatory exit stub is exempt from them, because a box that includes
    a part's label text can contain the pin tip while the stub itself is still
    legal geometry.  Passing the owning parts here is what makes a label-inclusive
    placement box safe to hand to the router.

    Returns a polyline from ``start`` to ``end`` inclusive: axis-aligned, no
    repeated vertex, no fold-back, minimum length and then fewest bends.  Raises
    :class:`RoutingError` when no such path exists inside the search area.
    """
    return _route(start, start_dir, end, end_dir, obstacles, (), (),
                  grid, clearance, bounds, own_boxes)


# ---------------------------------------------------------------------------
# route_net
# ---------------------------------------------------------------------------
def _normalise_pins(pins):
    """Validate a pin list and return canonical dicts."""
    _need(isinstance(pins, (list, tuple)) and len(pins) >= 2,
          "route_net needs at least two pins")
    normalised, seen, positions = [], set(), set()
    for index, pin in enumerate(pins):
        _need(isinstance(pin, dict), f"pin #{index + 1} must be a dict with key/position/direction")
        _need("key" in pin, f"pin #{index + 1} has no key")
        key = pin["key"]
        _need(key not in seen, f"duplicate pin key {key!r}")
        seen.add(key)
        position = _point(pin.get("position"), f"pin {key!r} position")
        _need(position not in positions,
              f"two pins of one net share the coordinate {position}; move the parts apart")
        positions.add(position)
        normalised.append({"key": key, "position": position,
                           "direction": _unit_direction(pin.get("direction"),
                                                        f"pin {key!r} direction")})
    return normalised


def _trunk_lines(pins, grid, clearance, part_boxes=()):
    """Candidate vertical trunk columns, best guess first.

    A trunk is always vertical because ``Circuit.connect_net`` builds its links
    by sorting the landing points on y: landings that share an x become straight
    links, which is the only shape the codec reproduces exactly.  A horizontal
    trunk would make it emit a dog-leg link whose corner is not a junction, and
    the layout would not survive the round trip.

    A column that runs through an obstacle is useless -- the links would be
    rejected -- so candidates are generated outwards from the pins until one is
    clear of every obstacle rectangle.

    The order matters because the caller has a shared expansion budget: the
    first candidate should be the one most likely to work.  When pins face
    **both** left and right, an inside column (between the leftmost and
    rightmost pin) is the only one both sides can reach without a U-turn, so
    those go first.  When every pin faces the same way, the outside column on
    that side gives the shortest branches.
    """
    xs = [pin["position"][0] for pin in pins]
    right = sum(1 for pin in pins if pin["direction"] == (1, 0))
    left = sum(1 for pin in pins if pin["direction"] == (-1, 0))
    near = max(TRUNK_SPACING_STEPS * grid, clearance)
    lo = min(xs)
    hi = max(xs)

    def clear(column, top, bottom):
        for box in part_boxes:
            if segment_hits_box((column, bottom), (column, top), box):
                return False
        return True

    top, bottom = max(pin["position"][1] for pin in pins), min(pin["position"][1] for pin in pins)
    result = []
    mixed = left > 0 and right > 0

    # When directions are mixed, start with inside columns — they are the only
    # ones every pin can reach with a single bend.  Walk inward from both sides
    # so the tightest (shortest branches) column wins.
    if mixed:
        for step in range(1, 9):
            for candidate in (lo + step * grid, hi - step * grid):
                if lo < candidate < hi and candidate not in result:
                    result.append(candidate)

    # Then try outside columns, starting from the side more pins point toward.
    sides = (1, -1) if right >= left else (-1, 1)
    for side in sides:
        base = hi if side > 0 else lo
        for step in range(1, 17):
            column = base + side * (near + (step - 1) * grid)
            if column in result:
                continue
            result.append(column)
            if clear(column, top, bottom):
                break

    # Any remaining inside columns we haven't offered yet (when the directions
    # were all one-sided, the mixed block above was skipped).
    if not mixed:
        for step in range(1, 9):
            for candidate in (lo + step * grid, hi - step * grid):
                if lo < candidate < hi and candidate not in result:
                    result.append(candidate)
    return result


def _landing_positions(pins, trunk, spacing, grid, offset=0):
    """One distinct landing point per pin on ``trunk``, ordered along it.

    Each landing keeps the pin's own y coordinate (the idiom
    ``Circuit.trunk_routes`` uses) and is pushed up in whole ``spacing`` steps
    when it would collide with the previous one.  Pushing only upwards keeps the
    chain sorted, so the trunk links never double back.

    ``offset`` shifts every landing by a whole number of ``grid`` steps.  That is
    how a later net gets a trunk column that an earlier wire already crosses: the
    landings move along the trunk instead of the whole column having to move.
    """
    landings, previous = {}, None
    for base, key in sorted((pin["position"][1], pin["key"]) for pin in pins):
        value = base + offset * grid
        if previous is not None:
            value = previous + spacing
            while value < base + offset * grid:
                value += spacing
        landings[key] = (trunk, value)
        previous = value
    return landings


def _trunk_attempt(pins, trunk, spacing, part_boxes, wire_paths, grid, bounds,
                   own_boxes=(), budget=None, offset=0):
    """Try to build one vertical-trunk layout; ``None`` when it does not fit.

    ``part_boxes`` are the final obstacle rectangles (already inflated by the
    caller), so the underlying router is called with ``clearance=0``.

    A branch has to arrive at its landing horizontally, because the trunk links
    run vertically through the landings and a branch sharing a segment with a
    link would be an overlap the codec rejects.  Which side it arrives from is
    not a free choice: the branch leaves its pin along the pin's own exit
    direction, so it must come in from the side it is already on, or, when the
    pin points away from the trunk, from the side it turns towards.  Both
    candidates are tried.
    """
    landings = _landing_positions(pins, trunk, spacing, grid, offset)
    order = sorted(landings.items(), key=lambda item: item[1][1])
    trunk_path = [(trunk, order[0][1][1]), (trunk, order[-1][1][1])]
    paths, drawn = {}, list(wire_paths)
    for pin in pins:
        landing = landings[pin["key"]]
        tip = pin["position"]
        if tip[0] <= trunk:
            primary, secondary = (-1, 0), (1, 0)
        else:
            primary, secondary = (1, 0), (-1, 0)
        path = None
        for approach in (primary, secondary):
            try:
                # The trunk itself is a keepout: a branch that ran along the
                # trunk column would overlap a link and the codec would reject
                # the whole net.  Only the branch's own landing is shared.
                path = _route(tip, pin["direction"], landing, approach,
                              part_boxes, drawn + [trunk_path], (landing,),
                              grid, 0, bounds, own_boxes, budget)
            except RoutingError:
                continue
            break
        if path is None:
            return None
        paths[pin["key"]] = path
        drawn.append(path)
    links = [{"first": first, "second": second, "points": [first, second]}
             for (_, first), (_, second) in zip(order, order[1:])]
    junctions = [point for _, point in order]
    for link in links:
        for box in part_boxes:
            if segment_hits_box(link["points"][0], link["points"][1], box):
                return None
    # Mirror the invariants wire_codec._junction_records enforces, because the
    # codec re-derives this exact layout from the branch tails and will reject it
    # if any of them fails.
    #
    # 1. A branch meets the trunk at its own landing and nowhere else: any other
    #    contact with a link would be an extra junction, pushing that node's
    #    degree past 4.
    for key, path in paths.items():
        landing = landings[key]
        for link in links:
            if not polylines_touch(link["points"], path):
                continue
            # Touching is legal only at the branch's own landing, and only if
            # that landing is an endpoint of this link.
            if landing in (tuple(link["first"]), tuple(link["second"])):
                continue
            return None
    # 2. Two branches never touch each other.
    branch_paths = list(paths.values())
    for index, path in enumerate(branch_paths):
        for other in branch_paths[:index]:
            if polylines_touch(path, other):
                return None
    # 3. Consecutive links meet at their shared junction; nothing else touches.
    for index, link in enumerate(links):
        for other in links[:index]:
            first = (tuple(link["first"]), tuple(link["second"]))
            second = (tuple(other["first"]), tuple(other["second"]))
            shared = [point for point in first if point in second]
            if polylines_touch(link["points"], other["points"], shared_endpoints=shared):
                return None
    return {"paths": paths, "links": links, "junctions": junctions}


def _steiner_attempt(pins, spacing, part_boxes, wire_paths, grid, bounds, own_boxes=(),
                   budget=None):
    """Prim-style incremental Steiner tree, expressed as branches + trunk links.

    The codec's contract is fixed: every pin gets one branch that ends on a
    junction, the junctions form a tree, every junction has degree 2..4 and no
    two wires overlap.  So this routine grows a *tree of junctions*:

    * the first two pins are joined through a fresh junction placed near the
      midpoint of their tips;
    * each remaining pin is routed to the cheapest junction it can reach.

    Picking a junction greedily can paint itself into a corner, so the join
    point and every later attachment are chosen by a bounded backtracking search
    over a small candidate set.  That is what makes this a real fallback rather
    than a second guess: when a single shared trunk column is impossible because
    the pins straddle an obstacle, a fork still works.

    ``_junction_records`` caps a junction at four wires, so the final layout is
    rejected here rather than by the writer.
    """
    if len(pins) < 3:
        return None
    # This is a fallback, not the primary strategy: cap the backtracking so a
    # genuinely impossible net fails fast instead of exploring every tree shape.
    search_budget = 64
    order = sorted(pins, key=lambda pin: (pin["position"][1], pin["position"][0],
                                          str(pin["key"])))
    tips = {pin["position"] for pin in pins}

    def approach_for(pin, landing):
        return (-1, 0) if pin["position"][0] <= landing[0] else (1, 0)

    def route_to(pin, landing, occupied):
        try:
            return _route(pin["position"], pin["direction"], landing,
                          approach_for(pin, landing), part_boxes, occupied, (),
                          grid, 0, bounds, own_boxes, budget)
        except RoutingError:
            return None

    def join_candidates(first, second):
        """Lattice points between the two tips, nearest the midpoint first."""
        xs = sorted((first["position"][0], second["position"][0]))
        lo, hi = xs
        ys = sorted((first["position"][1], second["position"][1]))
        mid_y = ys[0] + ((ys[1] - ys[0]) // (2 * grid)) * grid
        result = []
        x = lo + ((hi - lo) // (2 * grid)) * grid
        while lo <= x <= hi:
            result.append((x, mid_y))
            result.append((x, ys[0]))
            result.append((x, ys[1]))
            x += grid
        return [point for point in dict.fromkeys(result)
                if point not in tips and point[0] % grid == 0 and point[1] % grid == 0]

    def build(index, junctions, paths, drawn, depth):
        """Place pin ``index``; return the finished layout or ``None``."""
        nonlocal search_budget
        if index == len(order):
            return junctions, paths, drawn
        if depth > 24 or search_budget <= 0:
            return None
        search_budget -= 1
        pin = order[index]
        if index == 0:
            # Nothing to join yet: this pin only needs a home for its branch, so
            # give it its own junction directly beside the tip.
            for offset in (2 * grid, 3 * grid, 4 * grid, 6 * grid):
                for direction in ((1, 0), (-1, 0)):
                    landing = (pin["position"][0] + direction[0] * offset,
                               pin["position"][1])
                    if landing in tips or landing in junctions:
                        continue
                    path = route_to(pin, landing, drawn)
                    if path is None or any(polylines_touch(path, other) for other in drawn):
                        continue
                    found = build(index + 1, junctions + [landing],
                                  {**paths, pin["key"]: path}, drawn + [path],
                                  depth + 1)
                    if found is not None:
                        return found
            return None
        if index == 1:
            for landing in join_candidates(order[0], pin):
                local, candidate = list(drawn), {}
                ok = True
                for member in (order[0], pin):
                    path = route_to(member, landing, local)
                    if path is None:
                        ok = False
                        break
                    candidate[member["key"]] = path
                    local.append(path)
                if not ok:
                    continue
                if polylines_touch(candidate[order[0]["key"]], candidate[pin["key"]]):
                    continue
                merged = {**paths, **candidate}
                # The first pin's private junction is replaced by the shared one.
                rebuilt = [junction for junction in junctions
                           if tuple(paths[order[0]["key"]][-1]) != junction]
                found = build(index + 1, rebuilt + [landing], merged, local, depth + 1)
                if found is not None:
                    return found
            return None
        # Attach to an existing junction, cheapest first; try several so a dead
        # end does not sink the whole tree.
        options = []
        for landing in junctions:
            path = route_to(pin, landing, drawn)
            if path is None or any(polylines_touch(path, other) for other in drawn):
                continue
            options.append((polyline_length(path), landing, path))
        options.sort(key=lambda item: item[0])
        for _cost, landing, path in options[:3]:
            found = build(index + 1, list(junctions),
                          {**paths, pin["key"]: path}, drawn + [path], depth + 1)
            if found is not None:
                return found
        return None

    built = build(0, [], {}, list(wire_paths), 0)
    if built is None:
        return None
    junctions, paths, drawn = built
    junctions = list(dict.fromkeys(junctions))
    # Every branch must land on a junction; a pin whose tail is not one means the
    # growth produced something the codec cannot express.
    if any(tuple(path[-1]) not in junctions for path in paths.values()):
        return None
    # Link the junctions in the chain order the codec re-derives, so the stored
    # layout and the re-derived one agree exactly.
    chain = sorted(junctions, key=lambda point: (point[1], point[0]))
    trunk_x = max(point[0] for point in chain)
    links = []
    for first_node, second_node in zip(chain, chain[1:]):
        if first_node[0] == second_node[0]:
            points = [first_node, second_node]
        else:
            points = [first_node, (trunk_x, first_node[1]),
                      (trunk_x, second_node[1]), second_node]
        links.append({"first": first_node, "second": second_node, "points": points})
    for link in links:
        for box in part_boxes:
            for a, b in segments(link["points"]):
                if segment_hits_box(a, b, box):
                    return None
    everything = list(paths.values()) + [link["points"] for link in links]
    for index, path in enumerate(everything):
        for other in everything[:index]:
            shared = [point for point in path if point in other]
            if polylines_touch(path, other, shared_endpoints=shared):
                return None
    degree = {junction: 0 for junction in junctions}
    for path in paths.values():
        degree[tuple(path[-1])] += 1
    for link in links:
        degree[tuple(link["first"])] += 1
        degree[tuple(link["second"])] += 1
    if any(not 2 <= value <= 4 for value in degree.values()):
        return None
    return {"paths": paths, "links": links, "junctions": junctions}


def _draw_net(specs, part_boxes, wire_paths, *, grid, clearance, bounds,
              own_boxes=(), max_expansions=DEFAULT_MAX_EXPANSIONS):
    """Route one net.

    ``part_boxes`` must already be inflated to the caller's clearance; the only
    use of ``clearance`` here is to derive a sensible trunk landing spacing, so
    that a wide clearance also pushes the landings apart.  ``own_boxes`` are the
    rectangles of the parts that own this net's pins: every pin's exit stub is
    exempt from them (see :func:`_route`).
    """
    keys = [spec["key"] for spec in specs]
    if len(specs) == 2:
        first, second = specs
        path = _route(first["position"], first["direction"],
                      second["position"], second["direction"],
                      part_boxes, wire_paths, (), grid, 0, bounds, own_boxes)
        return {"style": "wire", "paths": {first["key"]: path}, "links": [],
                "junctions": [], "polyline": path, "length": polyline_length(path),
                "bends": path_bends(path), "pins": keys, "strategy": "direct"}
    # Landings only have to be distinct: a branch arrives horizontally at its own
    # landing while the trunk links run vertically between landings, so the two
    # can never share a segment.  One lattice step is therefore enough, and a
    # tight pitch matters because real parts put their pins one 0.1" apart (the
    # 80C51 port pins are exactly that).  Wider spacing is a fallback.
    minimal = max(1, _ceil_div(clearance, grid)) * grid
    spacings = []
    for value in (minimal, grid, 2 * grid, 3 * grid):
        if value >= minimal and value not in spacings:
            spacings.append(value)
    failures = []
    # Every attempt shares one expansion budget, so an unreachable net fails
    # after a bounded amount of work instead of exploring the whole sheet once
    # per candidate trunk column.
    budget = [DEFAULT_MAX_EXPANSIONS]
    # Trunk placement is the primary strategy, so it gets the widest search; the
    # four candidate columns are already ordered best-guess-first, and the wider
    # spacings only matter for pins that would otherwise collide.
    for spacing in spacings:
        for trunk in _trunk_lines(specs, grid, clearance, part_boxes):
            for offset in (0, 1, -1, 2, -2):
                if budget[0] <= 0:
                    break
                attempt = _trunk_attempt(specs, trunk, spacing, part_boxes,
                                         wire_paths, grid, bounds, own_boxes,
                                         budget, offset)
                if attempt is None:
                    failures.append(f"trunk x={trunk} spacing={spacing} offset={offset}")
                    continue
                length = sum(polyline_length(path) for path in attempt["paths"].values())
                length += sum(polyline_length(link["points"]) for link in attempt["links"])
                return {"style": "trunk", "paths": attempt["paths"],
                        "links": attempt["links"], "junctions": attempt["junctions"],
                        "polyline": None, "length": length,
                        "bends": sum(path_bends(path) for path in attempt["paths"].values()),
                        "pins": keys, "strategy": "vertical-trunk"}
    # A single shared trunk column is the idiom a hand-drawn bus uses, but it is
    # not the only legal layout: when the pins straddle an obstacle the trunk may
    # be impossible while an L-shaped or forked tree still fits.  Fall back to
    # Prim-style incremental Steiner growth.
    attempt = _steiner_attempt(specs, minimal, part_boxes, wire_paths, grid,
                               bounds, own_boxes, budget)
    if attempt is not None:
        length = sum(polyline_length(path) for path in attempt["paths"].values())
        length += sum(polyline_length(link["points"]) for link in attempt["links"])
        return {"style": "trunk", "paths": attempt["paths"], "links": attempt["links"],
                "junctions": attempt["junctions"], "polyline": None, "length": length,
                "bends": sum(path_bends(path) for path in attempt["paths"].values()),
                "pins": keys, "strategy": "steiner-tree"}
    raise RoutingError("no trunk layout fits this net (tried " + ", ".join(failures[:6])
                       + ("..." if len(failures) > 6 else "")
                       + "): the pins are boxed in or the clearance is too tight")


def route_net(pins, obstacles=(), *, grid=GRID, clearance=GRID, bounds=None, style="auto"):
    """Route one net of two or more pins.

    ``pins`` is a list of ``{"key", "position", "direction"}`` dicts; the key is
    opaque and is echoed back in ``paths``.  ``style`` is ``"auto"``, ``"wire"``
    or ``"trunk"`` -- all three mean "draw real wires"; ``"label"`` and ``"none"``
    are handled by :func:`plan`, because they draw no wires at all.

    Returns::

        {"style": "wire" | "trunk",
         "paths": {key: polyline},      # branch from that pin to a junction
         "links": [{"first": p, "second": q, "points": [p, q]}],
         "junctions": [p, ...],
         "polyline": polyline | None,   # two-pin nets only: the whole wire
         "length": int, "bends": int, "pins": [key, ...], "strategy": str}

    ``paths`` and ``links`` are exactly what ``Circuit.connect_net`` re-derives
    from the same branch tails, so the layout survives a save/verify round trip.
    """
    _need(style in ("auto", "wire", "trunk"),
          f"route_net draws real wires; style must be auto/wire/trunk, not {style!r}")
    specs = _normalise_pins(pins)
    _need(isinstance(grid, int) and not isinstance(grid, bool) and grid > 0,
          f"grid must be a positive integer, got {grid!r}")
    _need(isinstance(clearance, int) and not isinstance(clearance, bool) and clearance >= 0,
          f"clearance must be a non-negative integer, got {clearance!r}")
    part_boxes = [inflate(_box(box, "obstacle"), clearance) for box in obstacles]
    return _draw_net(specs, part_boxes, [], grid=grid, clearance=clearance, bounds=bounds)


# ---------------------------------------------------------------------------
# net planning over a whole design
# ---------------------------------------------------------------------------
class NetResult:
    """What :func:`plan` decided for one net, and why."""

    __slots__ = ("name", "requested", "style", "strategy", "reason", "pins",
                 "paths", "links", "junctions", "polyline", "length", "bends", "error")

    def __init__(self, name, requested, style, strategy, reason, pins, *,
                 paths=None, links=None, junctions=None, polyline=None,
                 length=0, bends=0, error=None):
        self.name = name
        self.requested = requested
        self.style = style
        self.strategy = strategy
        self.reason = reason
        self.pins = list(pins)
        self.paths = dict(paths or {})
        self.links = list(links or [])
        self.junctions = list(junctions or [])
        self.polyline = polyline
        self.length = length
        self.bends = bends
        self.error = error

    @property
    def drawn(self):
        return self.style in ("wire", "trunk")

    def to_dict(self):
        return {"name": self.name, "pins": [f"{ref}.{pin}" for ref, pin in self.pins],
                "requested": self.requested, "style": self.style,
                "strategy": self.strategy, "reason": self.reason,
                "length": self.length, "bends": self.bends, "error": self.error}

    def apply(self, circuit):
        """Draw this net on a ``component_codec.Circuit``.

        ``label`` nets become one label terminal per pin -- Proteus merges equal
        label text into one net, which is what makes a 16-key matrix readable --
        ``none`` nets draw nothing, and a failed net raises rather than quietly
        producing a broken sheet.
        """
        if self.style == "failed":
            raise RoutingError(f"net {self.name or '(unnamed)'} was not routed: {self.error}")
        if self.style == "none":
            return circuit
        if self.style == "label":
            _need(bool(self.name), "a label net needs a name")
            for ref, pin in self.pins:
                circuit.add_terminal("label", self.name, (ref, pin))
            return circuit
        if len(self.pins) == 2:
            _need(self.polyline is not None, "a two-pin wire net has no polyline")
            circuit.connect(self.pins[0], self.pins[1], points=self.polyline)
            return circuit
        _need(len(self.pins) >= 3, "a multi-pin net needs three or more pins")
        circuit.connect_net(self.pins, self.paths)
        return circuit

    def __repr__(self):
        return (f"<NetResult {self.name!r} {self.style}/{self.strategy} "
                f"len={self.length} bends={self.bends}>")


class NetPlan:
    """The router's decision for every net of a design."""

    def __init__(self, nets, *, elapsed=0.0, grid=GRID):
        self.nets = list(nets)
        self.elapsed = elapsed
        self.grid = grid

    def __iter__(self):
        return iter(self.nets)

    def __len__(self):
        return len(self.nets)

    def by_name(self, name):
        for net in self.nets:
            if net.name == name:
                return net
        return None

    @property
    def ok(self):
        return not any(net.style == "failed" for net in self.nets)

    @property
    def wire_length(self):
        return sum(net.length for net in self.nets)

    def report(self):
        """A machine-readable audit: one row per net, plus a summary."""
        counts = {}
        for net in self.nets:
            counts[net.style] = counts.get(net.style, 0) + 1
        total = self.wire_length
        return {
            "summary": {
                "nets": len(self.nets),
                "wire": counts.get("wire", 0),
                "trunk": counts.get("trunk", 0),
                "label": counts.get("label", 0),
                "none": counts.get("none", 0),
                "failed": counts.get("failed", 0),
                "drawn": counts.get("wire", 0) + counts.get("trunk", 0),
                "wire_length": total,
                "wire_length_mm": round(total / 100000.0, 3),
                "wire_length_grid": round(total / float(self.grid), 2),
                "bends": sum(net.bends for net in self.nets),
                "elapsed_s": round(self.elapsed, 4),
                "ok": self.ok,
            },
            "nets": [net.to_dict() for net in self.nets],
        }

    def format_report(self):
        """The report as a readable table, for the CLI and for debugging."""
        rows = [f"{'net':<20} {'pins':>4} {'want':<6} {'got':<6} {'strategy':<16} "
                f"{'length':>10} {'bends':>5}  reason"]
        for net in self.nets:
            rows.append(f"{net.name or '(unnamed)':<20} {len(net.pins):>4} "
                        f"{net.requested:<6} {net.style:<6} {net.strategy:<16} "
                        f"{net.length:>10} {net.bends:>5}  {net.reason}")
        summary = self.report()["summary"]
        rows.append("")
        rows.append(f"nets {summary['nets']}  drawn {summary['drawn']}  "
                    f"label {summary['label']}  none {summary['none']}  "
                    f"failed {summary['failed']}")
        rows.append(f"wire length {summary['wire_length']} native units "
                    f"= {summary['wire_length_mm']} mm "
                    f"= {summary['wire_length_grid']} grid steps")
        rows.append(f"bends {summary['bends']}   routing time {summary['elapsed_s']} s")
        return "\n".join(rows)

    def apply(self, circuit):
        """Draw every net on ``circuit`` in design order."""
        for net in self.nets:
            net.apply(circuit)
        return circuit

    def __repr__(self):
        return f"<NetPlan {len(self.nets)} nets ok={self.ok}>"


def _plan_order(model, pin_map):
    """Route order: few pins first, then short nets first, then design order.

    Measured, not assumed.  On the reference 9-part design this order draws 8
    nets as real wires while "longest net first" -- the usual maze-router rule --
    draws only 2 and takes 30x longer: a long net routed early must detour
    around everything and its detour then blocks the many short nets.  Routing
    the short, constrained nets first lets them take the direct path, and the
    long nets still find room because a two-pin net needs very little.

    Deterministic: pin count, then span, then design index break every tie.
    """
    ranked = []
    for index, net in enumerate(model.nets):
        known = [pin_map[key][0] for key in net.pins if key in pin_map]
        span = 0
        if known:
            span = (max(p[0] for p in known) - min(p[0] for p in known)
                    + max(p[1] for p in known) - min(p[1] for p in known))
        ranked.append((len(net.pins), span, index))
    return [index for _, _, index in sorted(ranked)]


def _plan_net(net, pin_map, boxes, wire_paths, *, grid, clearance, bounds, label_fallback):
    """Decide and route one net; only an explicit wire/trunk request may raise."""
    requested = getattr(net, "style", "auto") or "auto"
    pins = list(net.pins)
    name = getattr(net, "name", "") or ""
    missing = [key for key in pins if key not in pin_map]
    if missing:
        return NetResult(name, requested, "failed", "missing-geometry",
                         f"no pin geometry for {missing}", pins,
                         error=f"pins absent from pin_map: {missing}")
    specs = [{"key": key, "position": tuple(pin_map[key][0]),
              "direction": tuple(pin_map[key][1])} for key in pins]
    owners = {ref for ref, _ in pins}
    # Another part is a hard obstacle, inflated by the clearance.  A part that
    # owns a pin of this net is different: its box may include its own reference
    # and value text, which reaches *past* the pin tips, so the box can contain a
    # tip even though the tip is on the symbol's boundary.  Owning parts are
    # therefore passed as ``own_boxes``: every pin's mandatory exit stub is
    # exempt from them while everything past the stub is still checked.  That is
    # physically correct for every symbol and makes a label-inclusive placement
    # box safe to hand in.
    other_boxes = [inflate(box, clearance) for ref, box in boxes.items() if ref not in owners]
    own_boxes = [box for ref, box in boxes.items() if ref in owners]
    part_boxes = other_boxes + own_boxes

    if requested == "none":
        return NetResult(name, requested, "none", "declared",
                         "style 'none': the connection is declared, not drawn", pins)
    if requested == "label":
        if not name:
            return NetResult(name, requested, "failed", "label-unnamed",
                             "a label net needs a name", pins,
                             error="style 'label' needs a net name")
        return NetResult(name, requested, "label", "explicit-label",
                         "style 'label': identical net-label text joins the pins", pins)

    try:
        drawn = _draw_net(specs, part_boxes, list(wire_paths), grid=grid,
                          clearance=clearance, bounds=bounds, own_boxes=own_boxes)
    except RoutingError as exc:
        if requested in ("wire", "trunk"):
            raise RoutingError(f"net {name or pins!r}: {exc}") from exc
        if label_fallback and name:
            return NetResult(name, requested, "label", "label-fallback",
                             f"routing failed ({exc}); identical net labels join the pins",
                             pins)
        return NetResult(name, requested, "failed", "routing-failed",
                         f"routing failed and no label fallback applies: {exc}", pins,
                         error=str(exc))

    if len(specs) == 2:
        return NetResult(name, requested, "wire", drawn["strategy"],
                         "two pins, one orthogonal wire", pins,
                         paths=drawn["paths"], polyline=drawn["polyline"],
                         length=drawn["length"], bends=drawn["bends"])
    return NetResult(name, requested, drawn["style"], drawn["strategy"],
                     f"{len(specs)} pins on one shared vertical trunk", pins,
                     paths=drawn["paths"], links=drawn["links"],
                     junctions=drawn["junctions"], length=drawn["length"],
                     bends=drawn["bends"])


def plan(model, pin_map, boxes, *, grid=GRID, clearance=GRID, sheet=None,
         label_fallback=True):
    """Plan the routing of every net of a design.

    ``model`` is a :class:`design.Design`; ``pin_map`` maps ``(ref, pin)`` to
    ``(position, direction)`` exactly as ``Circuit.pins()`` reports it; ``boxes``
    maps ``ref`` to the part's occupied rectangle.  Every part that does not own
    a pin of the net being routed is an obstacle, and every wire already routed
    is one too, so two nets can never touch.

    The ``boxes`` contract
    ----------------------
    ``boxes`` are **obstacle** boxes: the rectangle a wire must not cross.  The
    symbol *body* -- the drawn outline including pin stubs -- is the ideal input,
    and that is what :func:`obstacle_boxes` returns when a caller has measured
    symbol geometry.  A box that also covers the reference and value *text* is
    acceptable, and is what ``placement.Placement.boxes`` supplies: text can
    reach past the pin tips, so such a box may contain a pin tip.  The router
    handles that case explicitly rather than by asking the caller to trim the
    box, because a pin's mandatory exit stub is legal geometry by construction --
    it starts on the symbol boundary and leaves.  Concretely, for a part that
    owns a pin of the net being routed:

    * the part is passed as ``own_boxes`` and its pin's exit stub is exempt from
      it, so the tip can always escape;
    * the part is not inflated by ``clearance`` (its neighbours are), because
      inflating it would swallow its own pin tips.

    Anything past the stub is still checked against every obstacle, so a
    label-inclusive box still keeps other wires off the text.

    ``sheet`` optionally clips routing to a rectangle (the drawing page).

    Per net: two pins become one wire; three or more become a trunk; a net whose
    geometry cannot be routed falls back to net labels when ``label_fallback`` is
    set and the net has a name.  A style written in the design is honoured --
    ``"wire"`` and ``"trunk"`` raise instead of silently becoming a label.
    """
    started = time.perf_counter()
    bounds = _box(sheet, "sheet") if sheet is not None else None
    boxes = {ref: _box(box, f"box for {ref}") for ref, box in (boxes or {}).items()}
    results = [None] * len(model.nets)
    wire_paths = []
    for index in _plan_order(model, pin_map):
        net = model.nets[index]
        result = _plan_net(net, pin_map, boxes, wire_paths, grid=grid,
                           clearance=clearance, bounds=bounds,
                           label_fallback=label_fallback)
        results[index] = result
        drawn = list(result.paths.values())
        drawn.extend(link["points"] for link in result.links)
        if result.polyline is not None:
            drawn.append(result.polyline)
        wire_paths.extend(drawn)
    elapsed = time.perf_counter() - started
    return NetPlan([result for result in results if result is not None],
                   elapsed=elapsed, grid=grid)


def obstacle_boxes(metrics, positions, orientation=None):
    """Build ``plan``'s ``boxes`` argument from measured symbol geometry.

    ``metrics`` is ``{device: symbol_metrics_dict}`` -- anything with ``outline``
    and, optionally, ``pins``/``directions``; ``positions`` is ``{ref: (x, y)}``
    in native units; ``orientation`` optionally maps ``ref`` to
    ``(rotation, (mirror_x, mirror_y))`` for rotated parts.

    The returned box per part is the drawn **outline** (body plus pin stubs),
    which is the correct obstacle for a wire: it never contains a pin tip, so
    routing needs no exemption for the common case.  Text boxes are deliberately
    excluded here -- a wire may legitimately pass near a label, and including the
    text would only make routing fail for no electrical reason.  Pass
    ``placement.Placement.boxes`` instead if you want the text reserved too; the
    router tolerates that (see :func:`plan`).
    """
    result = {}
    for ref, (x, y) in positions.items():
        item = metrics.get(ref)
        if item is None:
            continue
        x0, y0, x1, y1 = item["outline"]
        turn = (orientation or {}).get(ref)
        if turn:
            rotation, mirror = turn
            delta = (int(rotation) % 360) * 10
            if mirror[0]:
                delta |= 0x10000
            if mirror[1]:
                delta |= 0x20000
            x0, y0, x1, y1 = _turn_box((x0, y0, x1, y1), delta)
        result[ref] = (x0 + x, y0 + y, x1 + x, y1 + y)
    return result


def _turn_box(box, delta):
    """Bounding box of an axis-aligned rectangle after a rotation/reflection."""
    x0, y0, x1, y1 = box
    turned = [_transform(point, delta)
              for point in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
    xs = [point[0] for point in turned]
    ys = [point[1] for point in turned]
    return (min(xs), min(ys), max(xs), max(ys))


def _transform(point, rotation_raw=0):
    """Apply native X/Y reflections then a signed, tenths-degree rotation."""
    angle = rotation_raw & 0xFFFF
    angle = angle - 0x10000 if angle >= 0x8000 else angle
    x, y = point
    if rotation_raw & 0x10000:
        x = -x
    if rotation_raw & 0x20000:
        y = -y
    return ((x, y), (-y, x), (-x, -y), (y, -x))[(angle // 900) % 4]


def boxes_from_pins(pin_map, margin=0):
    """A crude part rectangle per reference, for callers with no placement data.

    The pins' own bounding box is a legal *obstacle* box: its boundary passes
    through every extreme pin tip, and :func:`segment_hits_box` treats a box edge
    as free and only its interior as blocked.  Inflating it would swallow the
    tips, so the default margin is zero.

    Prefer :func:`obstacle_boxes` (measured symbol outlines) or
    ``placement.Placement.boxes``; both are strictly better, and ``plan`` accepts
    either, including one that covers the part's label text.
    """
    _need(isinstance(margin, int) and not isinstance(margin, bool) and margin >= 0,
          f"margin must be a non-negative integer, got {margin!r}")
    grouped = {}
    for (ref, _pin), (position, _direction) in pin_map.items():
        x, y = position
        x0, y0, x1, y1 = grouped.get(ref, (x, y, x, y))
        grouped[ref] = (min(x0, x), min(y0, y), max(x1, x), max(y1, y))
    return {ref: inflate(box, margin) for ref, box in grouped.items()}


# ---------------------------------------------------------------------------
# CLI: debug one design
# ---------------------------------------------------------------------------
def _place(model, circuit):
    """Import the design's devices and place its parts.

    ``library/placement.py`` is an optional companion: when it exists and offers
    a ``plan(circuit, model)`` callable it does the layout, otherwise the
    design's own ``at`` coordinates are used.  The import is lazy and an
    ``ImportError`` is not an error here.
    """
    for device in model.devices():
        circuit.import_device(device, library=model.libraries().get(device))
    try:
        import placement
    except ImportError:
        placement = None
    if placement is not None:
        planner = getattr(placement, "plan", None)
        if callable(planner):
            try:
                planner(circuit, model)
            except Exception as exc:  # the companion is optional and may not fit yet
                print(f"warning: placement.plan failed ({type(exc).__name__}: {exc}); "
                      f"using the design's own coordinates", file=sys.stderr)
    factor = 1 if model.units == "native" else GRID
    placed = {item["ref"] for item in circuit.components()}
    for ref, part in model.parts.items():
        if ref in placed:
            continue
        if part.at is None:
            raise SystemExit(f"part {ref} has no position and nothing placed it")
        circuit.add(part.device, ref, part.value or part.device,
                    int(part.at[0]) * factor, int(part.at[1]) * factor,
                    rotation=part.rotation, mirror_x=part.mirror[0],
                    mirror_y=part.mirror[1])
    return circuit


def _load_design(path):
    from design import Design
    return Design.load(path).validate()


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Route a design JSON and print the strategy chosen for every net")
    parser.add_argument("--design", required=True, help="design .json file")
    parser.add_argument("--template", default=None,
                        help="Proteus sample project used as the empty template")
    parser.add_argument("--json", action="store_true", help="print the full plan as JSON")
    parser.add_argument("--save", default=None, help="write the routed project here")
    parser.add_argument("--clearance", type=int, default=GRID,
                        help=f"obstacle clearance in native units (default {GRID})")
    args = parser.parse_args(argv)

    here = Path(__file__).resolve().parent
    if str(here) not in sys.path:
        sys.path.insert(0, str(here))
    import component_codec as cc
    import paths as proteus_paths

    model = _load_design(args.design)
    template = args.template or proteus_paths.template_project()
    if template is None:
        raise SystemExit("no Proteus template found; pass --template")
    circuit = _place(model, cc.Circuit(template_project=template))

    pin_map = {(ref, pin["name"]): (pin["position"], pin["direction"])
               for ref in model.parts for pin in circuit.pins(ref)}
    boxes = boxes_from_pins(pin_map)
    result = plan(model, pin_map, boxes, clearance=args.clearance)
    print(result.format_report())
    if args.json:
        print(json.dumps(result.report(), indent=2))
    if args.save:
        result.apply(circuit)
        circuit.save(args.save, title=model.title or "routed design", overwrite=True)
        print(f"saved {Path(args.save).resolve()}")
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
