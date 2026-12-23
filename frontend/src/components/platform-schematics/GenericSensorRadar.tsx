import type { ComponentType } from 'react';
import type { SchematicProps } from './types';
import { SensorRadarSchematic } from './SensorRadarSchematic';

/** Generic radar visual for unregistered sensor-family variants. Defined once
 *  at module level so every lookup returns the same component reference;
 *  an inline arrow per call would remount the 3D subtree on each render. */
export const GenericSensorRadar: ComponentType<SchematicProps> = (p) => (
    <SensorRadarSchematic {...p} tier="MRAD" />
);
