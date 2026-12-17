export interface RotationAngles {
  x: number;
  y: number;
  z: number;
}

export const ZERO_ROTATION: Readonly<RotationAngles> = Object.freeze({ x: 0, y: 0, z: 0 });

export type ObjectRotationMap = Readonly<Record<number, RotationAngles>>;

export interface ObjectPosition {
  x: number;
  y: number;
}

export type ObjectPositionMap = Readonly<Record<number, ObjectPosition>>;

export const ZERO_POSITION: Readonly<ObjectPosition> = Object.freeze({ x: 0, y: 0 });

/** Lightweight placement-state helpers shared by the dialog and lazy editor. */
export function hasPosition(position: ObjectPosition | undefined): boolean {
  return Boolean(position && (position.x !== 0 || position.y !== 0));
}

export function hasRotation(rotation: RotationAngles | undefined): boolean {
  return Boolean(rotation && (rotation.x !== 0 || rotation.y !== 0 || rotation.z !== 0));
}
