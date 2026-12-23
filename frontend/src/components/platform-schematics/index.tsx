// =============================================================================
// platform-schematics — module entry point
// =============================================================================
// Two flavors of export:
//
// 1. NAMED — individual schematic components (LaserShoradSchematic,
//    ArtillerySchematic, etc.) for maintainer-view direct imports. These
//    were extracted verbatim from DiagnosticCanvas.tsx and continue to
//    serve that view.
//
// 2. SCHEMATIC_REGISTRY — string -> component map keyed by platform_variant.
//    The AssetVisual cascade (regional/HQ 3D maps) dispatches off this
//    registry. New platforms = new entry there, no cascade code change.
//    The registry and its lookups (findSchematic, resolveSchematic) live in
//    ./registry and are imported from there, so this file exports components
//    and types only.
//
// Coverage today is the full ORBAT enum from the customer sim
// (CoalitionHierarchy + CoalitionSensorArray schemas) plus the legacy DIS
// fleet (M1A2-SEPv3, AH-64E). New variants land in the registry; the
// AssetVisual handles missing entries via UnknownPlatformBadge fallback.
//
// See types.ts for the shared SchematicProps contract and the SensorTier /
// FacilityVariant discriminators baked into the registry closures.

// Re-export everything for direct consumers (maintainer view, tests).
export { LaserShoradSchematic } from './LaserShoradSchematic';
export { ArtillerySchematic } from './ArtillerySchematic';
export { QuadrupedSchematic } from './QuadrupedSchematic';
export { M1A2Schematic } from './M1A2Schematic';
export { SensorRadarSchematic } from './SensorRadarSchematic';
export { MilitaryFacilitySchematic } from './MilitaryFacilitySchematic';
export { CivilianFacilitySchematic } from './CivilianFacilitySchematic';
export { UnknownPlatformBadge } from './UnknownPlatformBadge';

// Legacy-name re-exports for maintainer-view imports that haven't been
// migrated yet. Each schematic file also defines these locally for direct
// import; re-exporting from the barrel keeps both import styles working.
export { LaserShorad } from './LaserShoradSchematic';
export { Artillery } from './ArtillerySchematic';
export { Quadruped } from './QuadrupedSchematic';
export { VehicleClassSchematic } from './M1A2Schematic';

export type { SchematicProps, SensorTier, FacilityVariant } from './types';
