---
name: flip-fluid
description: Build a SOP-level FLIP water or liquid simulation: container, source, collision, solver, compression and surfacing.
keywords: flip water liquid splash pour ocean tank fluid viscous honey
nodes: flipcontainer, flipsource, flipcollide, flipsolver, fluidcompress, particlefluidsurface::3.0, filecache::2.0, flipboundary
parms: flipcontainer.particlesep, flipcontainer.gridscale, flipcontainer.viscosity, flipcontainer.gravity, flipsolver.substeps, flipsolver.minimumsubsteps, flipsolver.timescale, flipsolver.startframe, flipcollide.velscale, particlefluidsurface::3.0.particlesep, particlefluidsurface::3.0.voxelsize, fluidcompress.particlesep
---
# FLIP fluid (SOP level)

## Chain
`flipcontainer` → `flipsource` (and `flipboundary` for continuous emission) → `flipcollide` → `flipsolver`
→ `fluidcompress` → `filecache::2.0` → `particlefluidsurface::3.0`

The SOP FLIP nodes pass several streams (sources, container, collisions). Wire every matching output to the
matching input; connecting only the first one leaves the solver without a container or colliders.

1. **`flipcontainer`.** `particlesep` is the resolution control for the whole network. Every downstream
   `particlesep` should follow it rather than hold its own number.
2. **`flipsource`.** Needs closed geometry with outward normals. Check that it contains particles.
3. **`flipcollide`.** Closed geometry again. Thin walls leak: make a wall at least 3 `particlesep` thick, or
   lower `particlesep`. Animated colliders need velocity.
4. **`flipsolver`.** Start with default substeps. Raise `minimumsubsteps` only when particles pass through
   fast colliders.

## Order of tuning
1. `particlesep` coarse: a few hundred thousand particles at most.
2. Fix leaks and scale.
3. `viscosity` and velocity for behaviour.
4. Halve `particlesep`: about 8 times the particles. Splash size changes too, so review again.
5. Surface last. Meshing problems are not simulation problems.

## Checks before asking for review
- Particle count over time. A steady fall in a closed tank is volume loss; a sudden fall is a leak.
- Largest particle speed. One extreme value usually means a collider starts inside the fluid.

## Ask the artist
- Does the liquid keep its volume from the first to the last frame?
- Do splashes break into sheets and drops, or into blobs?
- Does anything leak through or stick to the collider, and where?
