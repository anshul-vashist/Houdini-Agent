---
name: vellum-cloth-softbody
description: Simulate cloth, soft bodies, balloons, grains or hair with Vellum constraints and the SOP Vellum solver.
keywords: vellum cloth fabric flag curtain softbody balloon jelly hair rope grains drape
nodes: remesh::2.0, vellumconstraints, vellumsolver, vellumpostprocess, vellumio::2.0, vellumattachconstraints, vellumconstraints_grain
parms: vellumconstraints.constrainttype, vellumconstraints.thickness, vellumconstraints.stretchstiffness, vellumconstraints.bendstiffness, vellumsolver.substeps, vellumsolver.niter, vellumsolver.collisionsiter, vellumsolver.gravity, vellumsolver.startframe, vellumsolver.friction
---
# Vellum cloth and soft bodies

## Chain
even mesh → `vellumconstraints` → `vellumsolver` → `vellumpostprocess` → `vellumio::2.0`

`vellumconstraints` outputs geometry and constraints; both must reach the solver, with collision geometry on
the solver's third input.

1. **Mesh.** Use `remesh::2.0` for even triangles. A regular quad grid folds along its grid lines.
2. **`vellumconstraints`.** Set `constrainttype` first; it changes which parameters matter. Chain one node
   per behaviour, for example cloth, then pins, then pressure.
3. **`thickness`.** Must be less than half the shortest edge or the cloth pushes itself apart. It is the most
   common cause of jitter.
4. **Pins.** Pin to animation for held points. Check that the pin group is not empty.
5. **`vellumsolver`.** Collision geometry must not intersect the cloth on the start frame.

## Order of tuning
1. Coarse mesh, until the motion is right.
2. `bendstiffness` for the fabric feel. Change it by factors of 10.
3. If it stretches too much, raise `substeps` before `niter`. Raise `collisionsiter` for tunnelling.
4. Refine the mesh. Stiffness appears to change with resolution, so review again.

## Checks before asking for review
- No point has an extreme speed, and the bounding box stays near the collider.
- Edge lengths stay close to rest length unless stretch is wanted.

## Ask the artist
- Does it move like silk, cotton or leather, and which should it be?
- Is there jitter where it rests on the collider?
- Are the folds too large or too small for the object's size?
