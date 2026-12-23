import type { SensorArrayConfig } from './SensorArrayView';

// ---------------------------------------------------------------------------
// LTAMDS_CONFIG — three-face AESA radar. Values lifted verbatim from the
// original LtamdsView so visual output is identical.
// ---------------------------------------------------------------------------
export const LTAMDS_CONFIG: SensorArrayConfig = {
    title: 'LTAMDS Gen-4',
    subtitle: 'ARRAY DIAGNOSTIC INTERFACE @[//] SECTOR 7G',
    faces: [
        { cols: 8, rows: 14, pos: [0, 0, 2.51], rot: [0, 0, 0], name: 'PRIMARY NORTH' },
        { cols: 5, rows: 8,  pos: [-3.51, 0, -1], rot: [0, -Math.PI / 2, 0], name: 'SECTOR ALPHA' },
        { cols: 5, rows: 8,  pos: [3.51, 0, -1],  rot: [0,  Math.PI / 2, 0], name: 'SECTOR BETA'  },
    ],
    layers: [
        { name: 'RADAR UNIT',       cols: 0, rows: 0, prefix: 'TR',     elementSize: [0.5, 0.5, 0.15], spacing: 0.65 },
        { name: 'PROCESSOR BANK',   cols: 2, rows: 2, prefix: 'BOARD',  elementSize: [6, 6, 0.5],     spacing: 8, wireframe: true },
        { name: 'SIGNAL CONVERTER', cols: 2, rows: 2, prefix: 'MODULE', elementSize: [4, 4, 0.5],     spacing: 6, wireframe: true },
        { name: 'GAN MMIC CHIP',    cols: 2, rows: 2, prefix: 'CHIP',   elementSize: [2, 2, 0.5],     spacing: 3, wireframe: true },
    ],
    bannerNote: 'live data wiring pending RTI/Cyber DDS integration',
    housingSize: [7, 12, 5],
};

// ---------------------------------------------------------------------------
// MRAD_CONFIG — single-face Multi-Mission Radar variant. Same LTAMDS visual
// family (grey/slate housing, cyan element highlights, glitch text), but
// one face. Per-layer cols/rows/naming tuned for the MRAD's narrower drill
// tree (backplane → processor → MMIC). The mrad-sim Python service
// publishes per-element telemetry into mrad_element_telemetry; this
// component falls back to seeded-RNG synthesis when no live data yet.
// ---------------------------------------------------------------------------
export const MRAD_CONFIG: SensorArrayConfig = {
    title: 'MRAD Multi-Mission Radar',
    subtitle: 'ARRAY DIAGNOSTIC INTERFACE @[//] FORWARD-DEPLOYED',
    // IMPORTANT: cols×rows MUST match the sim's default.yaml MRAD
    // profile (openddil-logistics-sim/config/default.yaml). The path-
    // encoded element ids the sim publishes (TR-.../BOARD-i-j/MODULE-
    // i-j/CHIP-i-j) only resolve in liveTelemetry when both sides
    // agree on the grid. Full tree: 96 (face 8×12) × 6 (backplane 2×3)
    // × 4 (processor 2×2) × 9 (chip 3×3) = 23,712 elements (~5MB
    // serialized). Earlier reduced to 4,080 to hold WebGL context on
    // integrated GPUs; restored to 23,712 after a visual quality pass
    // (the trimmed-down array looked sparse compared to the original
    // dense grid + pulse animation). If WebGL context loss recurs on
    // a target deployment, the path back is in git history (commit
    // 3bf93d9 + 6a645df).
    faces: [
        { cols: 8, rows: 12, pos: [0, 0, 2.51], rot: [0, 0, 0], name: 'PRIMARY APERTURE' },
    ],
    layers: [
        { name: 'RADAR UNIT',     cols: 0, rows: 0, prefix: 'TR',     elementSize: [0.5, 0.5, 0.15], spacing: 0.65 },
        { name: 'BACKPLANE',      cols: 2, rows: 3, prefix: 'BOARD',  elementSize: [4, 4, 0.5],     spacing: 6, wireframe: true },
        { name: 'PROCESSOR BANK', cols: 2, rows: 2, prefix: 'MODULE', elementSize: [3, 3, 0.5],     spacing: 5, wireframe: true },
        { name: 'GAN MMIC CHIP',  cols: 3, rows: 3, prefix: 'CHIP',   elementSize: [1.5, 1.5, 0.4], spacing: 2.5, wireframe: true },
    ],
    // Short banner — DemoMockBanner prepends "Demo Mock — " on its
    // own, so don't repeat the marker. Result: "Demo Mock — source:
    // logistics-sim" (or whatever real producer is wired).
    bannerNote: 'source: logistics-sim',
    housingSize: [6, 9, 5],
};
