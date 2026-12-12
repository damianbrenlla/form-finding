# DBSW 3D Multi-Algorithm Form-Finding Engine
# Author: Damian Brenlla / DBSW 2026
# Pass 5 — Origin-aware boundary detection + robust edge-projection loads
#          for both cables (ForceDensity) and membranes (UnderwoodDR)
import numpy as np

class _CableLoadMixin:
    """Consistent cable loads: kN input, N internal units, mm geometry."""
    def _external_loads(self, nodes, edges, rest_lengths):
        n = len(nodes)
        loads = np.zeros((n, 3), dtype=float)
        if self.gamma_kn_m3 > 0.0:
            # gamma [kN/m3] -> N/mm3; member weight is lumped equally to ends.
            gamma_N_mm3 = self.gamma_kn_m3 * 1e-6
            for i, (u, v) in enumerate(edges):
                w = gamma_N_mm3 * self.area * rest_lengths[i]
                loads[u, 2] -= 0.5 * w
                loads[v, 2] -= 0.5 * w
        max_projection = float(getattr(self, 'max_load_projection_mm', np.inf))
        for ld in self.point_loads:
            pt = np.array([float(ld.get(k, 0.0)) for k in ('x','y','z')])
            force = np.array([float(ld.get(k, 0.0)) for k in ('Fx','Fy','Fz')]) * 1000.0
            if np.linalg.norm(force) < 1e-12:
                continue
            best = (np.inf, None, None, None)
            for ei, (u, v) in enumerate(edges):
                a, b = nodes[u], nodes[v]
                ab = b-a
                den = float(ab @ ab)
                if den < 1e-16:
                    continue
                t = float(np.clip(((pt-a) @ ab)/den, 0.0, 1.0))
                dist = float(np.linalg.norm(pt-(a+t*ab)))
                if dist < best[0]: best = (dist, int(u), int(v), t)
            dist, u, v, t = best
            if u is None:
                raise ValueError('Point load cannot be attached: cable network has no non-zero-length elements.')
            if dist > max_projection:
                raise ValueError(f'Point load is {dist:.1f} mm from the nearest cable; maximum permitted projection is {max_projection:.1f} mm.')
            loads[u] += (1.0-t)*force
            loads[v] += t*force
        return loads


class ForceDensitySolver(_CableLoadMixin):
    """Linear force-density form-finding. This is not an elastic cable analysis."""
    def __init__(self, domain, E_modulus=210000.0, area_mm2=100.0, prestress_force=0.0, point_loads=None, gamma_kn_m3=78.5, **kwargs):
        self.domain = domain
        self.E = max(float(E_modulus), 1.0)
        self.area = max(float(area_mm2), 1e-8)
        self.prestress = float(prestress_force)
        self.gamma_kn_m3 = max(float(gamma_kn_m3), 0.0)
        self.point_loads = point_loads if point_loads is not None else []
        self.max_load_projection_mm = float(kwargs.get('max_load_projection_mm', np.inf))
        ep = kwargs.get('edge_prestress_forces', getattr(domain, 'edge_prestress_N', None))
        self.edge_prestress_forces = ep

    def solve_equilibrium(self, iterations=1, invert_form=False, **kwargs):
        nodes = np.array(self.domain.nodes, dtype=float, copy=True)
        edges = np.array(self.domain.edges, dtype=int, copy=True)
        fixed = set(int(i) for i in self.domain.fixed_nodes)
        n, m = len(nodes), len(edges)
        diag = {'method':'Force Density Method (FDM)', 'slack_cables':0,
                'system_solved_linearly':False, 'converged':False,
                'iterations_run':0, 'relative_residual':0.0}
        if n == 0 or m == 0: return nodes, np.zeros(m), np.zeros((n,3)), diag
        if any(i < 0 or i >= n for i in fixed): raise ValueError('Support node index is outside the cable mesh.')
        free = [i for i in range(n) if i not in fixed]
        lengths = np.linalg.norm(nodes[edges[:,1]]-nodes[edges[:,0]], axis=1)
        if np.any(lengths <= 1e-8): raise ValueError('Cable network contains a zero-length element.')
        ep = self.edge_prestress_forces
        if ep is not None and len(ep) == m:
            q = np.asarray(ep, dtype=float) / lengths
        else:
            q = np.full(m, self.prestress / max(float(np.mean(lengths)), 1e-12))
        if np.any(q < -1e-9): raise ValueError('FDM prestress must be non-negative; cables cannot carry compression.')
        q = np.maximum(q, 0.0)
        loads = self._external_loads(nodes, edges, lengths)
        # A zero-density, unloaded network is a valid slack initial state. A loaded
        # zero-density network has no FDM stiffness and must not be regularised artificially.
        if np.all(q <= 1e-14):
            if free and np.linalg.norm(loads[free]) > 1e-8:
                raise ValueError('FDM cannot equilibrate external loads with zero prestress. Specify positive prestress or use nonlinear elastic cable analysis.')
            reactions = np.zeros((n,3), dtype=float)
            if fixed: reactions[list(fixed)] = -loads[list(fixed)]
            diag.update({'converged':True, 'slack_cables':m, 'system_solved_linearly':True})
            return nodes, np.zeros(m), reactions, diag
        fmap = {idx:j for j,idx in enumerate(free)}
        K = np.zeros((len(free),len(free)), dtype=float)
        Kf = np.zeros((len(free),len(fixed)), dtype=float)
        fixed_list = sorted(fixed); fixed_map = {idx:j for j,idx in enumerate(fixed_list)}
        for k,(u,v) in enumerate(edges):
            qk=q[k]
            for a,b in ((u,v),(v,u)):
                if a in fmap:
                    ia=fmap[a]; K[ia,ia]+=qk
                    if b in fmap: K[ia,fmap[b]]-=qk
                    elif b in fixed_map: Kf[ia,fixed_map[b]]-=qk
        if len(free):
            if np.linalg.matrix_rank(K, tol=max(np.linalg.norm(K,2),1.0)*1e-12) < len(free):
                raise ValueError('Singular FDM stiffness matrix: network is under-constrained or contains zero-force-density mechanisms.')
            nodes[free] = np.linalg.solve(K, loads[free]-Kf@nodes[fixed_list])
        axial = q*np.linalg.norm(nodes[edges[:,1]]-nodes[edges[:,0]],axis=1)
        internal = np.zeros((n,3), dtype=float)
        for k,(u,v) in enumerate(edges):
            d=nodes[v]-nodes[u]; L=np.linalg.norm(d)
            f=axial[k]*d/L
            internal[u]-=f; internal[v]+=f
        reactions=np.zeros((n,3),dtype=float)
        if fixed: reactions[list(fixed)] = internal[list(fixed)] - loads[list(fixed)]
        residual=internal-loads
        diag.update({'slack_cables':int(np.sum(axial<=1e-9)), 'system_solved_linearly':True,
                     'converged':bool(np.max(np.linalg.norm(residual[free],axis=1),initial=0.0)<1e-5),
                     'relative_residual':float(np.max(np.linalg.norm(residual[free],axis=1),initial=0.0)/max(np.linalg.norm(loads),1.0)),
                     'iterations_run':1})
        return nodes, axial, reactions, diag


class NonlinearElasticCableSolver(_CableLoadMixin):
    """3D geometrically nonlinear, tension-only truss/cable equilibrium solver.

    Small-strain Saint-Venant axial law with updated geometry and consistent
    material+geometric tangent. Input coordinates are mm, E is N/mm2, A mm2,
    forces are N internally (point-load input remains kN).
    """
    def __init__(self, domain, E_modulus=160000.0, area_mm2=100.0, prestress_force=0.0,
                 point_loads=None, gamma_kn_m3=78.5, **kwargs):
        self.domain=domain; self.E=max(float(E_modulus),1.0); self.area=max(float(area_mm2),1e-8)
        self.prestress=float(prestress_force); self.gamma_kn_m3=max(float(gamma_kn_m3),0.0)
        self.point_loads=point_loads if point_loads is not None else []
        self.max_load_projection_mm=float(kwargs.get('max_load_projection_mm',np.inf))
        self.edge_prestress_forces=kwargs.get('edge_prestress_forces',getattr(domain,'edge_prestress_N',None))

    def solve_equilibrium(self, iterations=200, rel_tol=1e-6, **kwargs):
        X0=np.array(self.domain.nodes,dtype=float,copy=True); edges=np.array(self.domain.edges,dtype=int,copy=True)
        n,m=len(X0),len(edges); fixed=set(int(i) for i in self.domain.fixed_nodes)
        if n==0 or m==0: return X0,np.zeros(m),np.zeros((n,3)),{'method':'Nonlinear elastic cable','converged':True,'iterations_run':0}
        if not fixed: raise ValueError('Nonlinear cable analysis requires at least one restrained node.')
        if any(i<0 or i>=n for i in fixed): raise ValueError('Support node index is outside the cable mesh.')
        free_dofs=np.array([3*i+j for i in range(n) if i not in fixed for j in range(3)],dtype=int)
        if len(free_dofs)==0: raise ValueError('No free cable degrees of freedom are available.')
        u=edges[:,0]; v=edges[:,1]
        Lref=np.linalg.norm(X0[v]-X0[u],axis=1)
        if np.any(Lref<=1e-8): raise ValueError('Cable network contains a zero-length element.')
        ep=self.edge_prestress_forces
        if ep is not None and len(ep)==m: T0=np.maximum(np.asarray(ep,dtype=float),0.0)
        else: T0=np.full(m,max(self.prestress,0.0),dtype=float)
        # Interpret the supplied geometry as the prestressed configuration. Derive
        # stress-free lengths so the specified initial tension is present at X0.
        strain0=T0/(self.E*self.area)
        if np.any(strain0>0.20): raise ValueError('Specified prestress implies more than 20% initial elastic strain; check units and prestress input.')
        L0=Lref/(1.0+strain0)
        ext=self._external_loads(X0,edges,Lref)
        X=X0.copy(); free_nodes=np.array([i for i in range(n) if i not in fixed],dtype=int)
        # An initially straight, completely unprestressed cable has zero transverse
        # tangent stiffness. A tiny load-directed imperfection selects the physical
        # deflected branch instead of adding fictitious cable stiffness.
        if np.max(T0, initial=0.0) <= 1e-10:
            transverse = ext.copy(); transverse[:, 0] = 0.0
            resultant = np.sum(transverse, axis=0)
            rnorm = float(np.linalg.norm(resultant))
            if rnorm > 1e-9:
                direction = resultant / rnorm
                scale = max(float(np.max(Lref)), 1.0) * 1e-5
                nodal_mag = np.linalg.norm(transverse, axis=1)
                peak = max(float(np.max(nodal_mag)), 1e-12)
                for ni in free_nodes:
                    weight = max(float(nodal_mag[ni]) / peak, 0.05)
                    X[ni] += direction * scale * weight
        converged=False; residual_norm=np.inf; initial_norm=None; last_step=0.0
        max_iter=max(1,int(iterations)); tol=max(float(rel_tol),1e-10)
        def assemble(coords, tangent=True):
            d=coords[v]-coords[u]; L=np.linalg.norm(d,axis=1)
            if np.any(L<=1e-10): raise ValueError('Nonlinear cable iteration collapsed an element to zero length.')
            e=d/L[:,None]; raw=self.E*self.area*(L-L0)/L0
            N=np.maximum(raw,0.0)  # tension-only: no compressive resistance
            fint=np.zeros((n,3),dtype=float); np.add.at(fint,u,-N[:,None]*e); np.add.at(fint,v,N[:,None]*e)
            if not tangent: return fint,N,L
            K=np.zeros((3*n,3*n),dtype=float)
            eye=np.eye(3)
            for k,(a,b) in enumerate(edges):
                if raw[k] <= 0.0: continue
                nn=N[k]; ek=e[k]; mat=self.E*self.area/L0[k]
                ke=mat*np.outer(ek,ek)+(nn/L[k])*(eye-np.outer(ek,ek))
                ia=slice(3*a,3*a+3); ib=slice(3*b,3*b+3)
                K[ia,ia]+=ke; K[ib,ib]+=ke; K[ia,ib]-=ke; K[ib,ia]-=ke
            return fint,N,L,K
        for it in range(max_iter):
            fint,N,L,K=assemble(X,True); R=(fint-ext).reshape(-1)[free_dofs]
            residual_norm=float(np.linalg.norm(R)); load_norm=max(float(np.linalg.norm(ext)),float(np.linalg.norm(T0)),1.0)
            if initial_norm is None: initial_norm=max(residual_norm,load_norm*1e-12)
            rel=residual_norm/load_norm
            if rel<=tol:
                converged=True; break
            Kff=K[np.ix_(free_dofs,free_dofs)]
            try: dx=np.linalg.solve(Kff,-R)
            except np.linalg.LinAlgError:
                # A cable-only structure can have mechanisms while slack. Do not
                # hide them with artificial stiffness; return an explicit diagnosis.
                raise ValueError('Nonlinear cable tangent is singular. The network may be slack, under-constrained, or require additional prestress/supports.')
            if not np.all(np.isfinite(dx)): raise ValueError('Nonlinear cable solver produced a non-finite displacement increment.')
            # Backtracking line search on total potential residual; reject steps
            # that worsen force imbalance, while preserving fixed support positions.
            base=X.copy(); alpha=1.0; accepted=False
            for _ in range(16):
                trial=base.copy(); trial.reshape(-1)[free_dofs]+=alpha*dx
                tf,_,_=assemble(trial,False); tr=float(np.linalg.norm((tf-ext).reshape(-1)[free_dofs]))
                if np.isfinite(tr) and (tr < residual_norm or alpha<=1/32768):
                    X=trial; accepted=True; last_step=float(np.max(np.abs(alpha*dx))) if len(dx) else 0.0; break
                alpha*=0.5
            if not accepted: raise ValueError('Nonlinear cable line search failed to find an equilibrium-improving step.')
        fint,N,L=assemble(X,False)
        residual=fint-ext
        reactions=np.zeros((n,3),dtype=float)
        fixed_list=sorted(fixed); reactions[fixed_list]=residual[fixed_list]
        free_res=float(np.max(np.linalg.norm(residual[free_nodes],axis=1),initial=0.0))
        rel_final=free_res/max(float(np.linalg.norm(ext)),float(np.linalg.norm(T0)),1.0)
        diag={'method':'Geometrically nonlinear elastic cable (tension-only truss)',
              'converged':bool(converged or rel_final<=tol), 'iterations_run':it+1,
              'relative_residual':float(rel_final), 'max_free_residual_N':free_res,
              'max_increment_mm':last_step, 'slack_cables':int(np.sum(N<=1e-8)),
              'max_strain':float(np.max((L-L0)/L0)), 'min_strain':float(np.min((L-L0)/L0)),
              'load_units':'kN input; N internal', 'length_units':'mm'}
        if not diag['converged']:
            raise ValueError(f'Nonlinear cable solver did not converge in {max_iter} iterations (relative residual {rel_final:.3e}).')
        return X,N,reactions,diag


class InvertedGravityDRSolver:
    def __init__(self, domain, E_modulus=33000.0, gamma_kn_m3=25.0, area_mm2=90000.0, point_loads=None, **kwargs):
        self.domain = domain
        self.E = max(float(E_modulus), 1.0)
        self.gamma_kn_m3 = max(float(gamma_kn_m3), 0.0)
        self.area = max(float(area_mm2), 1e-4)
        self.point_loads = point_loads if point_loads is not None else []

    def solve_equilibrium(self, iterations=1000, rel_tol=1e-4, **kwargs):
        nodes = np.copy(self.domain.nodes).astype(float)
        edges = np.copy(self.domain.edges).astype(int)
        fixed_nodes = set(self.domain.fixed_nodes)
        num_nodes = len(nodes)
        num_edges = len(edges)

        empty_diagnostics = {
            "method": "Vectorised Inverted Kinetic DR",
            "form_inverted": True,
            "iterations_run": 0,
            "converged": False,
            "relative_residual": 1.0,
        }
        if num_nodes == 0 or num_edges == 0:
            return nodes, np.zeros(num_edges), np.zeros((num_nodes, 3)), empty_diagnostics

        if len(fixed_nodes) < 3:
            raise ValueError("Kinematically unstable boundary conditions: Fewer than 3 fixed support nodes resolved.")

        fixed_pts = nodes[list(fixed_nodes)]
        vecs = fixed_pts[1:] - fixed_pts[0]
        if np.linalg.matrix_rank(vecs) < 2:
            raise ValueError("Kinematically unstable boundary conditions: Support nodes are collinear, leaving rotation unconstrained.")

        C = np.zeros((num_edges, num_nodes), dtype=float)
        for i, (u, v) in enumerate(edges):
            C[i, u] = -1.0
            C[i, v] = 1.0

        edge_vecs = nodes[edges[:, 1]] - nodes[edges[:, 0]]
        rest_lengths = np.linalg.norm(edge_vecs, axis=1)
        rest_lengths = np.where(rest_lengths < 1e-4, 1.0, rest_lengths)

        F_ext = np.zeros((num_nodes, 3), dtype=float)
        gamma_effective = self.gamma_kn_m3 if self.gamma_kn_m3 > 0 else 25.0
        density_kg_mm3 = (gamma_effective / 9.81) * 1e-6
        for i, (u, v) in enumerate(edges):
            L = rest_lengths[i]
            half_weight_N = ((density_kg_mm3 * self.area * L) * 9.81) / 2.0
            F_ext[u, 2] -= half_weight_N
            F_ext[v, 2] -= half_weight_N

        for ld in self.point_loads:
            px, py, pz = float(ld.get("x", 0)), float(ld.get("y", 0)), float(ld.get("z", 0))
            fz_N = float(ld.get("Fz", -10.0)) * 1000.0
            dists = np.linalg.norm(nodes - np.array([px, py, pz]), axis=1)
            closest_idx = int(np.argmin(dists))
            F_ext[closest_idx, 2] += fz_N

        total_ext_force_mag = np.max(np.linalg.norm(F_ext, axis=1)) if len(F_ext) > 0 else 1.0
        force_denom = max(total_ext_force_mag, 1.0)

        dt = 0.005
        k_edges = (self.E * self.area) / rest_lengths
        node_stiffness = np.abs(C.T) @ k_edges
        nodal_mass = np.maximum(0.5 * (dt ** 2) * node_stiffness * 2.5, 1e-6)[:, None]

        velocities = np.zeros((num_nodes, 3), dtype=float)
        prev_ke = 0.0
        free_mask = np.ones(num_nodes, dtype=bool)
        free_mask[list(fixed_nodes)] = False

        converged = False
        settled = False
        stop_reason = "iteration_cap"
        final_rel_res = 1.0
        iters_run = 0

        # Stall-based stop (see UnderwoodDRSolver for rationale). `converged`
        # is reserved for residual < rel_tol; a plateau is reported as
        # `settled` with stop_reason "residual_plateau".
        best_res = np.inf
        last_improvement_iter = 0
        stall_window = max(int(iterations * 0.05), 300)

        for it in range(max(iterations, 200)):
            iters_run = it + 1
            dXYZ = nodes[edges[:, 1]] - nodes[edges[:, 0]]
            curr_lengths = np.linalg.norm(dXYZ, axis=1)
            curr_lengths = np.where(curr_lengths < 1e-6, 1e-6, curr_lengths)
            unit_vecs = dXYZ / curr_lengths[:, None]
            strains = (curr_lengths - rest_lengths) / rest_lengths
            axial_forces = self.E * self.area * strains
            axial_forces = np.maximum(0.0, axial_forces)

            f_vecs = axial_forces[:, None] * unit_vecs
            F_int = np.zeros((num_nodes, 3), dtype=float)
            np.add.at(F_int, edges[:, 0], f_vecs)
            np.add.at(F_int, edges[:, 1], -f_vecs)

            R_residual = F_ext + F_int
            R_residual[~free_mask] = 0.0

            max_res = np.max(np.linalg.norm(R_residual, axis=1))
            final_rel_res = max_res / force_denom

            if final_rel_res < best_res * 0.999:
                best_res = final_rel_res
                last_improvement_iter = it
            if final_rel_res < rel_tol and it > 50:
                converged = True
                stop_reason = "residual_tolerance"
                break
            if it > 200 and (it - last_improvement_iter) >= stall_window:
                settled = True
                stop_reason = "residual_plateau"
                break

            accel = R_residual / nodal_mass
            velocities[free_mask] += accel[free_mask] * dt
            ke = 0.5 * np.sum(nodal_mass[free_mask] * (velocities[free_mask] ** 2))

            if ke < prev_ke and it > 5:
                velocities[free_mask] = 0.0
                prev_ke = 0.0
            else:
                prev_ke = ke

            nodes[free_mask] += velocities[free_mask] * dt

        reactions = np.zeros((num_nodes, 3), dtype=float)
        reactions[~free_mask] = -(F_int[~free_mask] + F_ext[~free_mask])

        free_indices = np.where(free_mask)[0]
        support_z = np.mean(nodes[list(fixed_nodes), 2]) if fixed_nodes else 0.0
        nodes[free_indices, 2] = support_z + (support_z - nodes[free_indices, 2])
        reactions[:, 2] = -reactions[:, 2]
        axial_forces = -np.abs(axial_forces)

        diagnostics = {
            "method": "Vectorised Inverted Kinetic DR",
            "form_inverted": True,
            "iterations_run": iters_run,
            "converged": converged,
            "settled": settled,
            "stop_reason": stop_reason,
            "relative_residual": round(float(final_rel_res), 6),
            "best_relative_residual": round(float(best_res), 6),
        }
        return nodes, axial_forces, reactions, diagnostics


class UnderwoodDRSolver:
    def __init__(
        self, domain, E_modulus=210000.0, gamma_kn_m3=78.5, area_mm2=90000.0,
        prestress_force=0.0, prestress_warp_N_mm=0.0, prestress_weft_N_mm=0.0,
        edge_cable_prestress_N=0.0, point_loads=None, **kwargs
    ):
        self.domain = domain
        self.E = max(float(E_modulus), 1.0)
        self.gamma_kn_m3 = max(float(gamma_kn_m3), 0.0)
        self.area = max(float(area_mm2), 1e-4)
        self.prestress = float(prestress_force)
        self.prestress_warp_N_mm = float(prestress_warp_N_mm)
        self.prestress_weft_N_mm = float(prestress_weft_N_mm)
        self.edge_cable_prestress_N = float(edge_cable_prestress_N)
        self.point_loads = point_loads if point_loads is not None else []

    def solve_equilibrium(self, iterations=1000, rel_tol=1e-4, **kwargs):
        nodes = np.copy(self.domain.nodes).astype(float)
        edges = np.copy(self.domain.edges).astype(int)
        fixed_nodes = set(self.domain.fixed_nodes)
        num_nodes = len(nodes)
        num_edges = len(edges)

        empty_diagnostics = {
            "method": "Vectorised Underwood Kinetic DR",
            "form_inverted": False,
            "iterations_run": 0,
            "converged": False,
            "relative_residual": 1.0,
        }
        if num_nodes == 0 or num_edges == 0:
            return nodes, np.zeros(num_edges), np.zeros((num_nodes, 3)), empty_diagnostics

        C = np.zeros((num_edges, num_nodes), dtype=float)
        for i, (u, v) in enumerate(edges):
            C[i, u] = -1.0
            C[i, v] = 1.0

        edge_vecs = nodes[edges[:, 1]] - nodes[edges[:, 0]]
        rest_lengths = np.linalg.norm(edge_vecs, axis=1)
        rest_lengths = np.where(rest_lengths < 1e-4, 1.0, rest_lengths)

        dy_spacing = float(getattr(self.domain, "dy", self.domain.Ly / max(self.domain.ny, 1)))
        dx_spacing = float(getattr(self.domain, "dx", self.domain.Lx / max(self.domain.nx, 1)))

        prestress_array = np.full(num_edges, self.prestress, dtype=float)
        if self.prestress_warp_N_mm > 0.0 or self.prestress_weft_N_mm > 0.0:
            dx = np.abs(edge_vecs[:, 0])
            dy = np.abs(edge_vecs[:, 1])
            is_warp = dx >= dy
            prestress_array = np.where(
                is_warp,
                self.prestress_warp_N_mm * dy_spacing,
                self.prestress_weft_N_mm * dx_spacing
            )

        # Origin-aware boundary detection for edge-cable prestress
        if self.edge_cable_prestress_N > 0.0:
            xmin = getattr(self.domain, "xmin", 0.0)
            xmax = getattr(self.domain, "xmax", self.domain.Lx)
            ymin = getattr(self.domain, "ymin", 0.0)
            ymax = getattr(self.domain, "ymax", self.domain.Ly)
            tol = 1e-3
            for i, (u, v) in enumerate(edges):
                xu, yu = self.domain.nodes[u, 0], self.domain.nodes[u, 1]
                xv, yv = self.domain.nodes[v, 0], self.domain.nodes[v, 1]
                u_bound = (xu < xmin + tol or xu > xmax - tol or yu < ymin + tol or yu > ymax - tol)
                v_bound = (xv < xmin + tol or xv > xmax - tol or yv < ymin + tol or yv > ymax - tol)
                if u_bound and v_bound:
                    prestress_array[i] += self.edge_cable_prestress_N

        unit_vecs_0 = edge_vecs / rest_lengths[:, None]
        f_prestress_vecs = prestress_array[:, None] * unit_vecs_0
        F_prestress_nodal = np.zeros((num_nodes, 3), dtype=float)
        np.add.at(F_prestress_nodal, edges[:, 0], f_prestress_vecs)
        np.add.at(F_prestress_nodal, edges[:, 1], -f_prestress_vecs)

        F_ext = np.zeros((num_nodes, 3), dtype=float)

        # Self-weight
        if self.gamma_kn_m3 > 0.0:
            density_kg_mm3 = (self.gamma_kn_m3 / 9.81) * 1e-6
            for i, (u, v) in enumerate(edges):
                L = rest_lengths[i]
                half_weight_N = ((density_kg_mm3 * self.area * L) * 9.81) / 2.0
                F_ext[u, 2] -= half_weight_N
                F_ext[v, 2] -= half_weight_N

        # ---------------------------------------------------------------
        # ROBUST EDGE-PROJECTION LOAD ATTACHMENT (same logic as cables)
        # ---------------------------------------------------------------
        for ld in self.point_loads:
            px = float(ld.get("x", 0.0))
            py = float(ld.get("y", 0.0))
            pz = float(ld.get("z", 0.0))
            fx_N = float(ld.get("Fx", 0.0)) * 1000.0
            fy_N = float(ld.get("Fy", 0.0)) * 1000.0
            fz_N = float(ld.get("Fz", 0.0)) * 1000.0
            load_pt = np.array([px, py, pz], dtype=float)
            force_vec = np.array([fx_N, fy_N, fz_N], dtype=float)

            if np.linalg.norm(force_vec) < 1e-9:
                continue

            best_dist = np.inf
            best_u = best_v = -1
            best_t = 0.5

            for ei, (u, v) in enumerate(edges):
                a = nodes[u]
                b = nodes[v]
                ab = b - a
                ab_len2 = np.dot(ab, ab)
                if ab_len2 < 1e-12:
                    continue
                t = np.clip(np.dot(load_pt - a, ab) / ab_len2, 0.0, 1.0)
                proj = a + t * ab
                dist = np.linalg.norm(load_pt - proj)
                if dist < best_dist:
                    best_dist = dist
                    best_u, best_v = u, v
                    best_t = t

            if best_u >= 0:
                w_u = 1.0 - best_t
                w_v = best_t
                # On a membrane we apply the force even if the node is fixed
                # (it simply increases the reaction).  For free nodes it
                # correctly distributes the load.
                F_ext[best_u] += w_u * force_vec
                F_ext[best_v] += w_v * force_vec

        total_ext_force_mag = np.max(np.linalg.norm(F_ext, axis=1)) if len(F_ext) > 0 else 1.0
        total_prestress_nodal_mag = np.max(np.linalg.norm(F_prestress_nodal, axis=1)) if len(F_prestress_nodal) > 0 else 1.0
        force_denom = max(total_ext_force_mag, total_prestress_nodal_mag, 1.0)

        dt = 0.005
        k_edges = (self.E * self.area) / rest_lengths
        node_stiffness = np.abs(C.T) @ k_edges
        nodal_mass = np.maximum(0.5 * (dt ** 2) * node_stiffness * 2.0, 1e-6)[:, None]

        velocities = np.zeros((num_nodes, 3), dtype=float)
        prev_ke = 0.0
        free_mask = np.ones(num_nodes, dtype=bool)
        free_mask[list(fixed_nodes)] = False

        converged = False
        settled = False
        stop_reason = "iteration_cap"
        final_rel_res = 1.0
        iters_run = 0

        # Stall-based stop: DR residuals oscillate with each kinetic-damping
        # cycle, so a fixed tolerance may never be met even though the form has
        # settled. We track the best (minimum) residual seen so far; if it fails
        # to improve meaningfully over a sliding window the system has
        # plateaued and we stop early instead of grinding to the cap. This is
        # NOT the same as tight convergence — `converged` is reserved for the
        # residual actually dropping below rel_tol; a plateau is reported as
        # `settled` with stop_reason "residual_plateau".
        best_res = np.inf
        last_improvement_iter = 0
        stall_window = max(int(iterations * 0.05), 300)

        for it in range(max(iterations, 200)):
            iters_run = it + 1
            dXYZ = nodes[edges[:, 1]] - nodes[edges[:, 0]]
            curr_lengths = np.linalg.norm(dXYZ, axis=1)
            curr_lengths = np.where(curr_lengths < 1e-6, 1e-6, curr_lengths)
            unit_vecs = dXYZ / curr_lengths[:, None]
            strains = (curr_lengths - rest_lengths) / rest_lengths
            axial_forces = (self.E * self.area * strains) + prestress_array

            if str(getattr(self.domain, "material_type", "")).lower() in ("membrane", "fabric"):
                axial_forces = np.maximum(0.0, axial_forces)

            f_vecs = axial_forces[:, None] * unit_vecs
            F_int = np.zeros((num_nodes, 3), dtype=float)
            np.add.at(F_int, edges[:, 0], f_vecs)
            np.add.at(F_int, edges[:, 1], -f_vecs)

            R_residual = F_ext + F_int
            R_residual[~free_mask] = 0.0

            max_res = np.max(np.linalg.norm(R_residual, axis=1))
            final_rel_res = max_res / force_denom

            # Track the best residual achieved; only count a meaningful
            # improvement (>0.1% gain) so numerical noise can't extend a run.
            if final_rel_res < best_res * 0.999:
                best_res = final_rel_res
                last_improvement_iter = it

            # Hard convergence: residual below the requested tolerance.
            if final_rel_res < rel_tol and it > 50:
                converged = True
                stop_reason = "residual_tolerance"
                break

            # Soft (plateau) stop: residual has not improved for a full window.
            if it > 200 and (it - last_improvement_iter) >= stall_window:
                settled = True
                stop_reason = "residual_plateau"
                break

            accel = R_residual / nodal_mass
            velocities[free_mask] += accel[free_mask] * dt
            ke = 0.5 * np.sum(nodal_mass[free_mask] * (velocities[free_mask] ** 2))

            if ke < prev_ke and it > 5:
                velocities[free_mask] = 0.0
                prev_ke = 0.0
            else:
                prev_ke = ke

            nodes[free_mask] += velocities[free_mask] * dt

        reactions = np.zeros((num_nodes, 3), dtype=float)
        reactions[~free_mask] = -(F_int[~free_mask] + F_ext[~free_mask])

        diagnostics = {
            "method": "Vectorised Underwood Kinetic DR",
            "form_inverted": False,
            "iterations_run": iters_run,
            "converged": converged,
            "settled": settled,
            "stop_reason": stop_reason,
            "relative_residual": round(float(final_rel_res), 6),
            "best_relative_residual": round(float(best_res), 6),
        }
        return nodes, axial_forces, reactions, diagnostics


class FormFindingSolverFactory:
    @staticmethod
    def create(material_type, domain, mat_props, **kwargs):
        mat_type = str(material_type).lower()
        if mat_type in ("cables", "cable"):
            mode = str(kwargs.pop("cable_analysis_mode", "fdm")).lower()
            solver_cls = NonlinearElasticCableSolver if mode in ("nonlinear", "elastic", "nonlinear_elastic") else ForceDensitySolver
            return solver_cls(domain=domain, E_modulus=mat_props.get("E", 160000.0), **kwargs)
        elif mat_type in ("concrete", "masonry", "stone"):
            return InvertedGravityDRSolver(domain=domain, E_modulus=mat_props.get("E", 33000.0), **kwargs)
        else:
            return UnderwoodDRSolver(domain=domain, E_modulus=mat_props.get("E", 210000.0), **kwargs)


class UniversalFormFindingSolver(UnderwoodDRSolver):
    pass
