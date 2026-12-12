DBSW Form-Finding
Browser-native 3D structural form-finding engine using Pyodide, WebAssembly,
NumPy and Three.js.
Cable calculation modes
Cable models now offer two distinct formulations:
Nonlinear elastic (tension-only) — geometrically nonlinear 3D truss/cable
equilibrium with axial stiffness `EA`, elastic extension, slackening, a
consistent material/geometric tangent, and support reactions. This is the
default cable analysis mode.
Force Density Method (FDM) — linear force-density form-finding using
prescribed initial force density. It is retained for shape-finding and does
not calculate elastic cable extension.
Coordinates are in mm, Young's modulus in MPa (= N/mm²), area in mm², and
point-load inputs in kN. Cable prestress values are in N. Self-weight uses the
material unit weight in kN/m³. Loads are attached to the nearest cable segment
using linear interpolation; the worker sets a 1000 mm maximum projection
distance to avoid silently applying remote loads to unrelated members.
The nonlinear solver uses the supplied geometry as the initially prestressed
configuration: initial prestress is converted to a compatible stress-free
length. A zero-prestress cable under transverse loading receives only a tiny
load-directed numerical imperfection to select the deflected equilibrium
branch; no artificial stiffness or minimum tension is added.
Regression tests
From this directory's parent, run:
```bash
python -m unittest discover -s tests -v
```
The tests cover zero-prestress FDM behaviour, support-applied load reactions,
load-projection rejection, elastic axial extension, prestressed cable sag,
global reaction equilibrium, and an initially unprestressed cable under
transverse loading.
These are solver regression tests, not independent certification or validation
for design use. Additional benchmark comparisons, load-step studies and
independent review are required before engineering reliance.
