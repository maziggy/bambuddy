import * as THREE from 'three';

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

export function hasPosition(position: ObjectPosition | undefined): boolean {
  return Boolean(position && (position.x !== 0 || position.y !== 0));
}

export function hasRotation(rotation: RotationAngles | undefined): boolean {
  return Boolean(rotation && (rotation.x !== 0 || rotation.y !== 0 || rotation.z !== 0));
}

/** Keep handles and inputs in one familiar turn instead of accumulating 360s. */
export function normalizeAngle(value: number): number {
  if (!Number.isFinite(value)) return 0;
  const wrapped = ((value + 180) % 360 + 360) % 360 - 180;
  const rounded = Math.round(wrapped * 1000) / 1000;
  return Object.is(rounded, -0) ? 0 : rounded;
}

// ModelViewer maps printer (X right, Y back, Z up) to Three (X right, Y up,
// Z forward) with a -90 degree turn about X. Convert the whole matrix rather
// than independently relabelling Euler fields: their composition order matters.
const PRINTER_TO_VIEWER = new THREE.Matrix4().makeRotationX(-Math.PI / 2);
const VIEWER_TO_PRINTER = PRINTER_TO_VIEWER.clone().invert();

export function printerRotationMatrix(rotation: RotationAngles): THREE.Matrix4 {
  const euler = new THREE.Euler(
    THREE.MathUtils.degToRad(rotation.x),
    THREE.MathUtils.degToRad(rotation.y),
    THREE.MathUtils.degToRad(rotation.z),
    'ZYX',
  );
  return new THREE.Matrix4().makeRotationFromEuler(euler);
}

export function viewerQuaternion(rotation: RotationAngles): THREE.Quaternion {
  const matrix = PRINTER_TO_VIEWER.clone()
    .multiply(printerRotationMatrix(rotation))
    .multiply(VIEWER_TO_PRINTER);
  return new THREE.Quaternion().setFromRotationMatrix(matrix);
}

export function anglesFromViewerQuaternion(quaternion: THREE.Quaternion): RotationAngles {
  const viewerMatrix = new THREE.Matrix4().makeRotationFromQuaternion(quaternion);
  const printerMatrix = VIEWER_TO_PRINTER.clone().multiply(viewerMatrix).multiply(PRINTER_TO_VIEWER);
  const euler = new THREE.Euler().setFromRotationMatrix(printerMatrix, 'ZYX');
  return {
    x: normalizeAngle(THREE.MathUtils.radToDeg(euler.x)),
    y: normalizeAngle(THREE.MathUtils.radToDeg(euler.y)),
    z: normalizeAngle(THREE.MathUtils.radToDeg(euler.z)),
  };
}

/** Bounds of an instance in its parent's coordinates, excluding outer placement. */
export function instanceBounds(instance: THREE.Group): THREE.Box3 {
  instance.updateMatrix();
  const bounds = new THREE.Box3();
  instance.traverse((child) => {
    if (!(child instanceof THREE.Mesh)) return;
    child.updateMatrix();
    if (!child.geometry.boundingBox) child.geometry.computeBoundingBox();
    if (!child.geometry.boundingBox) return;
    const matrix = instance.matrix.clone().multiply(child.matrix);
    bounds.union(child.geometry.boundingBox.clone().applyMatrix4(matrix));
  });
  return bounds;
}
