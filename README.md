# Bed HomeKit

Personal Home Assistant integration exposing two bed covers and three actions
as one compound HomeKit accessory. Bed movement is delegated to existing HA
entities; this component does not access Bluetooth itself.

## Installation with HACS

Add `https://github.com/VladLikov/bed_homekit` as a custom repository with type
**Integration**, download **Bed HomeKit**, and restart Home Assistant.

For an existing manual installation, keep your YAML and existing
`.storage/bed_homekit/accessory.state`. Do not remove the accessory from Apple
Home and do not reset pairing. HACS replaces only the component code.

For a new installation, see `examples/configuration-snippet.yaml` and
`examples/bed_homekit.yaml`; replace the example address with the HA host address
and select your existing cover/button entities. The local HA notification
provides the pairing code.

## Positions and command feedback (0.2.4)

Apple Home can send head and leg targets together in a scene. The bridge
forwards the latest pending target for each section to Adjustable Bed.
Hold Position, Flat, and Zero Gravity supersede pending targets for both sections.

Current Position follows measurements from Home Assistant. During a feedback
gap the accessory signals Status Fault and keeps the last measured percentage.
Before the first measurement, individual position reads report a communication
error. An online cover can still accept an explicit target. While a target is
pending, Target Position shows the request. After a failure or cancellation it
returns to the measured percentage, or reports missing feedback when no
measurement is available. A failed command keeps its fault until a subsequent
position command succeeds. If Hold Position, Flat, or Zero Gravity fails, both
sections show a fault. A subsequent confirmed position clears the fault for its
own section. Lighting actions leave both sections' positions and faults intact.
HomeKit accepts writes before physical completion.

## Version 0.2.3

Names written by Apple Home to ConfiguredName are saved in HA storage and
restored when the component starts. Rename the services once after installation
if older versions already reset them. Storage file:
`.storage/bed_homekit.service_names`. Keep it when migrating Home Assistant.
Pairing identity, service identifiers, entity mappings and position behavior
are preserved. Position uses 0 percent lowered and 100 percent raised.

Validation: 50 tests passed, including real characteristic writes, runtime
recreation, stable service IDs, unchanged pairing file and a local HAP listener.
Ruff passed; Pyright reported zero errors and warnings. Persistence after an
actual iPhone rename and HA restart still needs user validation.

To roll back, install the prior saved component folder and restart HA while
preserving YAML and pairing storage.
