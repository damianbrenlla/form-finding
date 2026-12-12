"""Regression tests for the cable FDM and nonlinear elastic formulations."""
import unittest
from types import SimpleNamespace
import numpy as np

from python_core.solvers_ff import ForceDensitySolver, NonlinearElasticCableSolver, FormFindingSolverFactory
from python_core.materials import FormFindingMaterialRegistry
from python_core.domain_ff import FormFindingDomain3D


def domain(nodes, edges, fixed):
    return SimpleNamespace(nodes=np.asarray(nodes, dtype=float),
                           edges=np.asarray(edges, dtype=int),
                           fixed_nodes=set(fixed))


class CableSolverTests(unittest.TestCase):
    def test_zero_prestress_fdm_is_slack_not_artificially_tensioned(self):
        d = domain([[0, 0, 0], [500, 0, 0], [1000, 0, 0]],
                   [[0, 1], [1, 2]], [0, 2])
        _, tension, _, diag = ForceDensitySolver(
            d, prestress_force=0, gamma_kn_m3=0).solve_equilibrium()
        np.testing.assert_allclose(tension, 0)
        self.assertEqual(diag['slack_cables'], 2)

    def test_fdm_reaction_includes_load_applied_at_support(self):
        d = domain([[0, 0, 0], [500, 0, 0], [1000, 0, 0]],
                   [[0, 1], [1, 2]], [0, 2])
        _, _, reactions, _ = ForceDensitySolver(
            d, prestress_force=10000, gamma_kn_m3=0,
            point_loads=[{'x': 0, 'y': 0, 'z': 0, 'Fz': -5}]
        ).solve_equilibrium()
        self.assertAlmostEqual(float(reactions[:, 2].sum()), 5000, places=6)

    def test_fdm_rejects_distant_load_projection(self):
        d = domain([[0, 0, 0], [1000, 0, 0]], [[0, 1]], [0, 1])
        solver = ForceDensitySolver(
            d, prestress_force=1000, gamma_kn_m3=0,
            point_loads=[{'x': 500, 'y': 5000, 'z': 0, 'Fz': -1}],
            max_load_projection_mm=100)
        with self.assertRaisesRegex(ValueError, 'maximum permitted projection'):
            solver.solve_equilibrium()

    def test_nonlinear_axial_extension_matches_ea_relation(self):
        d = domain([[0, 0, 0], [1000, 0, 0]], [[0, 1]], [0])
        x, tension, reactions, diag = NonlinearElasticCableSolver(
            d, E_modulus=200000, area_mm2=100, prestress_force=1000,
            gamma_kn_m3=0,
            point_loads=[{'x': 1000, 'y': 0, 'z': 0, 'Fx': 10}],
            max_load_projection_mm=1).solve_equilibrium(iterations=100, rel_tol=1e-9)
        self.assertTrue(diag['converged'])
        self.assertAlmostEqual(tension[0], 10000, places=4)
        self.assertAlmostEqual(x[1, 0], 1000.4499775, places=5)
        self.assertAlmostEqual(reactions[0, 0], -10000, places=4)

    def test_prestressed_cable_sags_and_balances_global_load(self):
        d = domain([[0, 0, 0], [500, 0, 0], [1000, 0, 0]],
                   [[0, 1], [1, 2]], [0, 2])
        x, tension, reactions, diag = NonlinearElasticCableSolver(
            d, E_modulus=160000, area_mm2=452.39, prestress_force=500000,
            gamma_kn_m3=0,
            point_loads=[{'x': 500, 'y': 0, 'z': 0, 'Fz': -12.5}],
            max_load_projection_mm=1).solve_equilibrium(iterations=300, rel_tol=1e-7)
        self.assertTrue(diag['converged'])
        self.assertLess(x[1, 2], 0)
        self.assertTrue(np.all(tension > 0))
        np.testing.assert_allclose(reactions.sum(axis=0), [0, 0, 12500], atol=0.1)

    def test_shared_spiral_strand_case_runs_in_nonlinear_mode(self):
        props = FormFindingMaterialRegistry.resolve_properties({
            'material_type': 'cables', 'material_grade': 'Spiral Strand (1x19)',
            'custom_E': 33000, 'custom_gamma_kn_m3': 25
        })
        d = FormFindingDomain3D(0, 6000, 0, 1, 0, 36, 1,
                                material_type='cables', build_topology=False)
        d.build_cable_network(
            [{'x': 0, 'y': 0, 'z': 0}, {'x': 6000, 'y': 0, 'z': 0}],
            [{'id': 'C1', 'start': {'type': 'support', 'index': 0},
              'end': {'type': 'support', 'index': 1}, 'segments': 12,
              'prestress_N': 500000}])
        area = np.pi * 12.0**2
        solver = FormFindingSolverFactory.create(
            material_type='cables', domain=d, mat_props=props,
            area_mm2=area, prestress_force=500000,
            gamma_kn_m3=props['gamma_kn_m3'],
            point_loads=[{'x': 1800, 'y': 0, 'z': 0, 'Fx': 0, 'Fy': 0, 'Fz': -12.5}],
            cable_analysis_mode='nonlinear', max_load_projection_mm=1000)
        x, tension, reactions, diag = solver.solve_equilibrium(iterations=20000, rel_tol=1e-4)
        self.assertEqual(len(x), 13)  # 12 segments; nx=36 is not the cable row's segment count.
        self.assertTrue(diag['converged'])
        self.assertAlmostEqual(float(-np.min(x[:, 2])), 30.06, delta=0.5)
        self.assertTrue(np.all(tension > 0))
        total_weight = props['gamma_kn_m3'] * 1e-6 * area * 6000
        np.testing.assert_allclose(reactions.sum(axis=0),
                                   [0, 0, 12500 + total_weight], atol=1.5)

    def test_unprestressed_cable_can_find_load_deflected_branch(self):
        d = domain([[0, 0, 0], [500, 0, 0], [1000, 0, 0]],
                   [[0, 1], [1, 2]], [0, 2])
        x, tension, _, diag = NonlinearElasticCableSolver(
            d, E_modulus=160000, area_mm2=452.39, prestress_force=0,
            gamma_kn_m3=0,
            point_loads=[{'x': 500, 'y': 0, 'z': 0, 'Fz': -1}],
            max_load_projection_mm=1).solve_equilibrium(iterations=500, rel_tol=1e-6)
        self.assertTrue(diag['converged'])
        self.assertLess(x[1, 2], 0)
        self.assertTrue(np.all(tension > 0))


if __name__ == '__main__':
    unittest.main()
