# DBSW Spatial Form-Finding Network Domain
# Author: Damian Brenlla / DBSW 2026
# v13 — Arbitrary bounding box (negative coordinates now inside the domain), forced
#       grid lines at every support coordinate so a support always lands on a real
#       node (add_point_support now fails LOUDLY instead of silently doing nothing),
#       and inverse-distance-weighted seeding across ALL supports in place of the
#       old 4-corner-only bilinear bucket classifier.

import numpy as np


class FormFindingDomain3D:
    def __init__(
        self,
        xmin: float,
        xmax: float,
        ymin: float,
        ymax: float,
        Lz: float,
        nx: int,
        ny: int,
        forced_x=None,
        forced_y=None,
        geometry_preset: str = "surface_grid",
        material_type: str = "cables",
        build_topology: bool = True
    ):
        self.xmin = float(xmin)
        self.xmax = float(xmax) if xmax > xmin else float(xmin) + 1.0
        self.ymin = float(ymin)
        self.ymax = float(ymax) if ymax > ymin else float(ymin) + 1.0

        # Kept for backwards compatibility with any code (incl. solvers) that reads
        # domain.Lx / domain.Ly as the SPAN of the domain — never assume origin is 0.
        self.Lx = self.xmax - self.xmin
        self.Ly = self.ymax - self.ymin
        self.Lz = float(Lz)
        self.nx = int(max(nx, 2))
        self.ny = int(max(ny, 2))
        self.geometry_preset = geometry_preset
        self.material_type = str(material_type).lower()

        self.nodes = []
        self.edges = []
        self.fixed_nodes = set()
        self.node_loads = {}
        # Triangle connectivity (filled for irregular/polygon meshes; None for
        # the legacy structured rectangular grid, where the frontend rebuilds
        # triangles from the nx/ny stride).
        self.triangles = None

        self._x_lin = None
        self._y_lin = None

        if build_topology:
            self._build_network_topology(forced_x or [], forced_y or [])

            # Average spacing (grid may now be non-uniform due to forced lines near
            # supports) — used for tolerance checks and prestress-per-metre widths.
            self.dx = float(np.mean(np.diff(self._x_lin))) if len(self._x_lin) > 1 else 0.0
            self.dy = float(np.mean(np.diff(self._y_lin))) if len(self._y_lin) > 1 else 0.0
        else:
            # Pre-built mesh path: nodes/edges/fixed_nodes/triangles are injected
            # directly by the caller (e.g. an irregular polygon Delaunay mesh built
            # in the worker). Provide sane dx/dy fallbacks so solvers that read
            # domain.dx/dy for prestress-per-metre widths don't divide by zero.
            self.dx = self.Lx / max(self.nx, 1)
            self.dy = self.Ly / max(self.ny, 1)
            self.nodes = np.zeros((0, 3), dtype=float)
            self.edges = np.zeros((0, 2), dtype=int)

    def _build_network_topology(self, forced_x, forced_y):
        is_pure_cable = self.material_type in ("cables", "cable")

        if is_pure_cable:
            x_lin = np.linspace(self.xmin, self.xmax, self.nx + 1)
            y_lin = np.linspace(self.ymin, self.ymax, self.nx + 1)
            self._x_lin, self._y_lin = x_lin, y_lin
            for i in range(self.nx + 1):
                self.nodes.append([x_lin[i], y_lin[i], 0.0])
                if i < self.nx:
                    self.edges.append([i, i + 1])
        else:
            x_lin = np.linspace(self.xmin, self.xmax, self.nx + 1)
            y_lin = np.linspace(self.ymin, self.ymax, self.ny + 1)

            # CRITICAL FIX: force every support coordinate to be an exact grid line
            # instead of hoping the nearest sampled line falls within tolerance.
            # np.union1d also sorts + dedups, so passing raw (possibly repeated)
            # support coordinates straight through is safe.
            if len(forced_x) > 0:
                x_lin = np.union1d(x_lin, np.asarray(forced_x, dtype=float))
            if len(forced_y) > 0:
                y_lin = np.union1d(y_lin, np.asarray(forced_y, dtype=float))

            self._x_lin, self._y_lin = x_lin, y_lin

            grid_map = {}
            node_idx = 0
            for i, x in enumerate(x_lin):
                for j, y in enumerate(y_lin):
                    self.nodes.append([x, y, 0.0])
                    grid_map[(i, j)] = node_idx
                    node_idx += 1

            nx_actual = len(x_lin) - 1
            ny_actual = len(y_lin) - 1
            for i in range(nx_actual + 1):
                for j in range(ny_actual + 1):
                    curr = grid_map[(i, j)]
                    if i < nx_actual:
                        self.edges.append([curr, grid_map[(i + 1, j)]])
                    if j < ny_actual:
                        self.edges.append([curr, grid_map[(i, j + 1)]])
                    if i < nx_actual and j < ny_actual:
                        self.edges.append([curr, grid_map[(i + 1, j + 1)]])
                        self.edges.append([grid_map[(i + 1, j)], grid_map[(i, j + 1)]])

            # Forced lines mean actual resolution may exceed the requested nx/ny —
            # keep these in sync so downstream tolerance math stays correct.
            self.nx = nx_actual
            self.ny = ny_actual

        self.nodes = np.array(self.nodes, dtype=float)
        self.edges = np.array(self.edges, dtype=int)

    def _auto_tolerance(self) -> float:
        dx = self.Lx / self.nx if self.nx > 0 else 100.0
        dy = self.Ly / self.ny if self.ny > 0 else 100.0
        # Forced grid lines put a real node at every support coordinate, so this
        # only needs to cover floating-point slop — not "nearest sampled line".
        return max(dx, dy) * 0.51

    def apply_idw_surface_interpolation(self, seed_z_map: dict, power: float = 2.0):
        """
        Seeds initial Z-elevations for all FREE nodes using inverse-distance
        weighting against every declared support point — not just 4 corners —
        so line supports, off-corner points, and negative-coordinate supports
        all contribute correctly to the starting shape.
        STRICT GUARDRAIL: only runs for 2D surface manifolds, never 1D cables.
        Never overwrites Z of nodes already locked by point/line supports.
        """
        if self.material_type in ("cables", "cable") or len(self.nodes) == 0:
            return
        if not seed_z_map:
            return

        pts = np.array(list(seed_z_map.keys()), dtype=float)      # (P, 2)
        zvals = np.array(list(seed_z_map.values()), dtype=float)  # (P,)

        free_mask = np.ones(len(self.nodes), dtype=bool)
        if self.fixed_nodes:
            free_mask[list(self.fixed_nodes)] = False

        free_xy = self.nodes[free_mask, :2]
        if len(free_xy) == 0:
            return

        # Distance from every free node to every seed point: (N_free, P)
        diffs = free_xy[:, None, :] - pts[None, :, :]
        dists = np.linalg.norm(diffs, axis=2)

        weights = 1.0 / np.maximum(dists, 1e-6) ** power
        z_interp = (weights @ zvals) / np.sum(weights, axis=1)

        # A free node that happens to sit exactly on a seed point (distance ~0)
        # takes that seed's Z directly rather than the IDW blend.
        exact_hit = dists < 1e-6
        any_exact = np.any(exact_hit, axis=1)
        if np.any(any_exact):
            for row in np.where(any_exact)[0]:
                z_interp[row] = zvals[np.argmax(exact_hit[row])]

        self.nodes[free_mask, 2] = z_interp

    def add_point_support(self, x: float, y: float, z: float, tol: float = None):
        if tol is None:
            tol = self._auto_tolerance()

        pt_2d = np.array([float(x), float(y)])
        dists_2d = np.linalg.norm(self.nodes[:, :2] - pt_2d, axis=1)
        idx = int(np.argmin(dists_2d))

        if dists_2d[idx] <= tol or self.material_type in ("cables", "cable"):
            self.fixed_nodes.add(idx)
            self.nodes[idx] = [float(x), float(y), float(z)]

            if self.material_type in ("cables", "cable") and len(self.fixed_nodes) >= 2:
                fixed_list = sorted(list(self.fixed_nodes))
                p1_idx, p2_idx = fixed_list[0], fixed_list[-1]
                pos1 = self.nodes[p1_idx].copy()
                pos2 = self.nodes[p2_idx].copy()
                for axis in range(3):
                    self.nodes[:, axis] = np.linspace(pos1[axis], pos2[axis], len(self.nodes))
            return idx

        # CRITICAL FIX: fail loudly instead of silently doing nothing. With forced
        # grid lines in place (see worker_ff.js) this should essentially never
        # trigger — if it does, something upstream failed to register the support
        # coordinate as a forced grid line, and that's a bug worth surfacing.
        raise ValueError(
            f"Point support at ({x}, {y}) is {dists_2d[idx]:.2f}mm from the nearest "
            f"mesh node — outside tolerance ({tol:.2f}mm). It was NOT attached, which "
            f"is why the fabric was dropping at this location."
        )

    def add_line_support(self, axis: str = "x", value: float = 0.0, tol: float = None):
        if tol is None:
            tol = self._auto_tolerance()

        axis_map = {"x": 0, "y": 1, "z": 2}
        col = axis_map[axis.lower()]
        matches = np.where(np.abs(self.nodes[:, col] - value) <= tol)[0]
        for idx in matches:
            self.fixed_nodes.add(int(idx))

    def add_line_support_3d(self, p1: tuple, p2: tuple, tol: float = None):
        """
        Constrains boundary nodes along a 3D line support vector.
        Already-fixed point-support nodes are NOT moved to the line.
        """
        p1_arr = np.array(p1, dtype=float)
        p2_arr = np.array(p2, dtype=float)
        line_vec = p2_arr - p1_arr
        line_len = np.linalg.norm(line_vec)

        if line_len < 1e-3:
            self.add_point_support(p1_arr[0], p1_arr[1], p1_arr[2], tol)
            return

        line_dir = line_vec / line_len

        dx = self.Lx / self.nx if self.nx > 0 else 100.0
        dy = self.Ly / self.ny if self.ny > 0 else 100.0

        perp_x = -line_dir[1]
        perp_y = line_dir[0]
        directional_spacing = np.sqrt((dx * perp_x) ** 2 + (dy * perp_y) ** 2)
        effective_tol = max(directional_spacing * 1.25, 10.0) if tol is None else tol

        candidate_indices = (
            self.get_boundary_nodes()
            if self.material_type not in ("cables", "cable")
            else range(len(self.nodes))
        )

        for idx in candidate_indices:
            node = self.nodes[idx]
            node_vec = node - p1_arr
            proj_len = np.dot(node_vec, line_dir)

            if -effective_tol <= proj_len <= line_len + effective_tol:
                proj_pt = p1_arr + np.clip(proj_len, 0.0, line_len) * line_dir
                dist = np.linalg.norm(node - proj_pt)
                if dist <= effective_tol:
                    already_fixed = idx in self.fixed_nodes
                    self.fixed_nodes.add(idx)
                    if not already_fixed:
                        self.nodes[idx] = proj_pt

    def add_edge_support(self, edge: str = "all"):
        tol = self._auto_tolerance()
        if edge in ("all", "x0"):
            self.add_line_support("x", self.xmin, tol)
        if edge in ("all", "xmax"):
            self.add_line_support("x", self.xmax, tol)
        if edge in ("all", "y0"):
            self.add_line_support("y", self.ymin, tol)
        if edge in ("all", "ymax"):
            self.add_line_support("y", self.ymax, tol)

    def get_boundary_nodes(self) -> np.ndarray:
        dx = self.Lx / self.nx if self.nx > 0 else 100.0
        dy = self.Ly / self.ny if self.ny > 0 else 100.0
        tol = max(dx, dy) * 0.51
        mask = (
            (np.abs(self.nodes[:, 0] - self.xmin) < tol)
            | (np.abs(self.nodes[:, 0] - self.xmax) < tol)
            | (np.abs(self.nodes[:, 1] - self.ymin) < tol)
            | (np.abs(self.nodes[:, 1] - self.ymax) < tol)
        )
        return np.where(mask)[0]

    def get_stats(self) -> dict:
        return {
            "num_nodes": len(self.nodes),
            "num_edges": len(self.edges),
            "num_fixed": len(self.fixed_nodes),
            "grid_spacing_x": self.dx,
            "grid_spacing_y": self.dy,
            "xmin": self.xmin, "xmax": self.xmax,
            "ymin": self.ymin, "ymax": self.ymax,
        }

    def build_cable_network(self, supports, cables):
        """
        Build a multi-cable pin-jointed network.

        supports: list of dicts with x, y, z (mm). Each becomes a fixed node.
        cables: list of dicts:
          {
            "id": "C1",
            "start": {"type": "support", "index": 0}
                     | {"type": "on_cable", "cable_id": "C1", "t": 0.5},
            "end":   <same>,
            "segments": 12,
            "prestress_N": 5000.0
          }

        Endpoints may attach to supports or to intermediate parameters t∈[0,1]
        along other cables. Attachment points are forced as real nodes and shared
        so cables interconnect. Populates self.nodes, self.edges, self.fixed_nodes,
        and self.edge_prestress_N (length = num edges).
        """
        if not supports:
            raise ValueError("Cable network requires at least one support point.")
        if not cables:
            raise ValueError("Cable network requires at least one cable definition.")

        # Normalise cable ids to strings and validate references
        cable_by_id = {}
        for i, c in enumerate(cables):
            cid = str(c.get("id") or f"C{i+1}")
            if cid in cable_by_id:
                raise ValueError(f"Duplicate cable id '{cid}'.")
            cable_by_id[cid] = dict(c)
            cable_by_id[cid]["id"] = cid

        def _ref_key(ref):
            rtype = str(ref.get("type", "support")).lower()
            if rtype == "support":
                return ("support", int(ref.get("index", 0)))
            if rtype == "on_cable":
                return ("on_cable", str(ref.get("cable_id", "")), round(float(ref.get("t", 0.5)), 6))
            raise ValueError(f"Unknown joint reference type '{rtype}'.")

        # Collect forced sample parameters on each cable (always include 0 and 1)
        forced_t = {cid: {0.0, 1.0} for cid in cable_by_id}
        for c in cable_by_id.values():
            for end_name in ("start", "end"):
                ref = c.get(end_name) or {}
                if str(ref.get("type", "")).lower() == "on_cable":
                    parent = str(ref.get("cable_id", ""))
                    t = float(ref.get("t", 0.5))
                    if parent not in forced_t:
                        raise ValueError(
                            f"Cable '{c['id']}' references unknown cable '{parent}'."
                        )
                    forced_t[parent].add(float(np.clip(t, 0.0, 1.0)))

        # Dependency order: a cable that is only a target of on_cable can be built
        # anytime; a cable whose endpoint is on_cable(parent) needs parent first.
        remaining = set(cable_by_id.keys())
        order = []
        while remaining:
            progress = False
            for cid in list(remaining):
                deps = []
                for end_name in ("start", "end"):
                    ref = cable_by_id[cid].get(end_name) or {}
                    if str(ref.get("type", "")).lower() == "on_cable":
                        deps.append(str(ref.get("cable_id", "")))
                if all(d in order or d == cid for d in deps):
                    # self-attachment at end is ok only after partial build — forbid pure cycle
                    if cid in deps and not all(d == cid for d in deps):
                        pass
                    if any(d not in order and d != cid for d in deps):
                        continue
                    if any(d == cid for d in deps):
                        raise ValueError(
                            f"Cable '{cid}' cannot attach to itself as an endpoint dependency."
                        )
                    order.append(cid)
                    remaining.remove(cid)
                    progress = True
            if not progress:
                raise ValueError(
                    "Circular cable attachment dependency. "
                    "Ensure cables that host attachments are defined without depending on their children."
                )

        nodes = []
        edges = []
        edge_prestress = []
        edge_cable_ids = []
        fixed = set()
        support_node = {}
        # Map (cable_id, t_rounded) -> node index for shared attachments
        cable_t_node = {}

        def _add_node(xyz, is_fixed=False):
            idx = len(nodes)
            nodes.append([float(xyz[0]), float(xyz[1]), float(xyz[2])])
            if is_fixed:
                fixed.add(idx)
            return idx

        for si, s in enumerate(supports):
            xyz = [
                float(s.get("x", 0.0)),
                float(s.get("y", 0.0)),
                float(s.get("z", 0.0)),
            ]
            support_node[si] = _add_node(xyz, is_fixed=True)

        def _resolve_endpoint(ref, building_cid=None):
            rtype = str(ref.get("type", "support")).lower()
            if rtype == "support":
                si = int(ref.get("index", 0))
                if si not in support_node:
                    raise ValueError(
                        f"Support index {si} out of range (0..{len(supports)-1})."
                    )
                return support_node[si]
            if rtype == "on_cable":
                parent = str(ref.get("cable_id", ""))
                t = float(np.clip(float(ref.get("t", 0.5)), 0.0, 1.0))
                key = (parent, round(t, 6))
                if key not in cable_t_node:
                    raise ValueError(
                        f"Attachment on cable '{parent}' at t={t} is not available. "
                        "Build host cables before dependent cables."
                    )
                return cable_t_node[key]
            raise ValueError(f"Unknown endpoint type '{rtype}'.")

        for cid in order:
            c = cable_by_id[cid]
            segs = max(int(c.get("segments", self.nx) or self.nx), 1)
            prestress_N = float(c.get("prestress_N", c.get("prestress", 0.0)) or 0.0)
            start_ref = c.get("start") or {"type": "support", "index": 0}
            end_ref = c.get("end") or {"type": "support", "index": min(1, len(supports) - 1)}

            # Sample parameters: uniform segments ∪ forced attachment ts on this cable
            t_set = set(float(t) for t in forced_t[cid])
            for k in range(segs + 1):
                t_set.add(k / float(segs))
            t_samples = sorted(t_set)

            # Endpoint coordinates from already-resolved nodes or supports
            # For start/end that are on_cable, node already exists.
            # For support, node exists.
            n_start = _resolve_endpoint(start_ref, cid)
            n_end = _resolve_endpoint(end_ref, cid)
            p0 = np.array(nodes[n_start], dtype=float)
            p1 = np.array(nodes[n_end], dtype=float)

            # Create / reuse nodes along the cable
            node_along = []
            for t in t_samples:
                key = (cid, round(t, 6))
                if abs(t) < 1e-9:
                    node_along.append(n_start)
                    cable_t_node[key] = n_start
                elif abs(t - 1.0) < 1e-9:
                    node_along.append(n_end)
                    cable_t_node[key] = n_end
                elif key in cable_t_node:
                    node_along.append(cable_t_node[key])
                else:
                    xyz = (1.0 - t) * p0 + t * p1
                    ni = _add_node(xyz, is_fixed=False)
                    cable_t_node[key] = ni
                    node_along.append(ni)

            for a, b in zip(node_along[:-1], node_along[1:]):
                if a == b:
                    continue
                edges.append([int(a), int(b)])
                edge_prestress.append(prestress_N)
                edge_cable_ids.append(cid)

        if not edges:
            raise ValueError("Cable network produced no edges. Check cable endpoints.")

        self.nodes = np.array(nodes, dtype=float)
        self.edges = np.array(edges, dtype=int)
        self.fixed_nodes = set(fixed)
        self.edge_prestress_N = np.array(edge_prestress, dtype=float)
        self.edge_cable_ids = list(edge_cable_ids)
        self.triangles = None

        # Domain extents from node cloud
        self.xmin = float(np.min(self.nodes[:, 0]))
        self.xmax = float(np.max(self.nodes[:, 0]))
        self.ymin = float(np.min(self.nodes[:, 1]))
        self.ymax = float(np.max(self.nodes[:, 1]))
        self.Lx = max(self.xmax - self.xmin, 1.0)
        self.Ly = max(self.ymax - self.ymin, 1.0)
        self.nx = max(len(edges), 1)
        self.ny = 1
        self.dx = self.Lx / max(self.nx, 1)
        self.dy = self.Ly / max(self.ny, 1)
        self._x_lin = np.array([self.xmin, self.xmax])
        self._y_lin = np.array([self.ymin, self.ymax])
        self.cable_t_node = cable_t_node
        self.support_node_map = support_node

