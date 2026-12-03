# Changelog

All notable changes of cypilot. The version is in `pyproject.toml` and
`src/cypilot/__init__.py`; a tag `vX.Y.Z` on `main` makes the GitHub release
(`.github/workflows/release.yml`).

## [0.1.0] - 2026-12-03

The first release. It follows UNIMOC v0.5.2 (`DEFAULT_UNIMOC_REF`).

### Commissioning (new with UNIMOC v0.5)

- **Commissioning view** in three steps for a UNIMOC drive: startup aid,
  motor identification, controller. The startup aid moved here from the
  Control view.
- **Motor identification** (`core/identification.py`,
  `/api/nodes/{id}/identification`, `cypilot-ctl identify`): M1 (R_s, dead
  time), M2 (L_d, L_q), M5 (Hall offset and order), M4 (one turn at the set
  pole pairs), M3 (psi_PM by a coast-down). The motor turns only after the
  confirmation of the free shaft; after M4 the operator confirms the turn or
  corrects the pole pairs and turns again. The results stand next to the
  present settings with the change and the drive's checks; the approved ones
  are applied with APPLY_IDENTIFICATION (UNIMOC v0.5.1; a v0.5.0 drive gets
  the registers written) and stored.
- **Controller** (`core/tuning.py`, `/api/nodes/{id}/tuning`,
  `cypilot-ctl tune`): current, speed and position gains from the motor data
  and one bandwidth per loop, written live; a step test of the d or q current
  or the speed on the enabled drive with plot, rise time, overshoot and
  settling time; the previous step stays for the comparison.
- Stop all, the operator's lease and a disconnect abort a running
  identification like the startup aid.
- The demo device has the identification, the motor and loop settings and a
  PMSM model behind current and speed setpoints.

### UNIMOC v0.5.2

- Pin of the release; the tests run against its DSDL and `native_sim`.
- Heartbeat bit 7 (local control): the accelerator has the drive.

### Earlier work in this release

The web app with the cymon features (bus, nodes, registers with the
description file, control with the lease, plots, scope, runs, simulation,
monitor and publish, log, Wi-Fi of the Pi), the CLI `cypilot-ctl`, the
startup aid and homing of UNIMOC v0.4.0, settings profiles, and the
executables for Linux and Windows (PRs #1 to #16).
