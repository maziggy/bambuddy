import { useEffect, useMemo, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import * as THREE from 'three';
import { OrbitControls } from 'three/examples/jsm/controls/OrbitControls.js';
import { TransformControls } from 'three/examples/jsm/controls/TransformControls.js';
import { mergeGeometries } from 'three/examples/jsm/utils/BufferGeometryUtils.js';
import { STLLoader } from 'three/examples/jsm/loaders/STLLoader.js';
import { RoomEnvironment } from 'three/examples/jsm/environments/RoomEnvironment.js';
import JSZip from 'jszip';
import { Loader2, RotateCcw, ZoomIn, ZoomOut } from 'lucide-react';
import { Button } from './Button';
import { getAuthToken } from '../api/client';
import type { StepWorkerMesh, StepWorkerResponse } from '../workers/stepPreview.worker';
import {
  anglesFromViewerQuaternion,
  instanceBounds,
  viewerQuaternion,
  ZERO_ROTATION,
  type ObjectPosition,
  type ObjectPositionMap,
  type ObjectRotationMap,
  type RotationAngles,
  ZERO_POSITION,
} from '../utils/objectRotation';

export interface EditableModelObject {
  instanceIndex: number;
  name: string | null;
  plateId: number | null;
}

// STEP triangulation runs in a dedicated worker (#2976): OpenCascade-as-WASM
// takes seconds on a real assembly and its embind glue needs an eval-relaxed
// CSP that only the worker's own script response carries (see the worker
// file and security_headers_middleware in backend/app/main.py). The worker —
// and with it the ~7 MB wasm — loads on the first STEP preview and is then
// kept warm for the page's lifetime.
let stepWorker: Worker | null = null;
let stepRequestId = 0;
const stepPendingRequests = new Map<
  number,
  { resolve: (meshes: StepWorkerMesh[]) => void; reject: (err: Error) => void }
>();

function failAllStepRequests(message: string): void {
  for (const pending of stepPendingRequests.values()) {
    pending.reject(new Error(message));
  }
  stepPendingRequests.clear();
}

function getStepWorker(): Worker {
  if (!stepWorker) {
    const worker = new Worker(new URL('../workers/stepPreview.worker.ts', import.meta.url), { type: 'module' });
    worker.onmessage = (event: MessageEvent<StepWorkerResponse>) => {
      const pending = stepPendingRequests.get(event.data.id);
      if (!pending) return;
      stepPendingRequests.delete(event.data.id);
      if (event.data.ok) {
        pending.resolve(event.data.meshes);
      } else {
        pending.reject(new Error(event.data.reason));
      }
    };
    // A crashed or unloadable worker is dropped so the next preview attempt
    // starts a fresh one instead of reusing a dead instance.
    worker.onerror = () => {
      failAllStepRequests('error');
      worker.terminate();
      if (stepWorker === worker) stepWorker = null;
    };
    stepWorker = worker;
  }
  return stepWorker;
}

function parseStepInWorker(buffer: ArrayBuffer): Promise<StepWorkerMesh[]> {
  return new Promise((resolve, reject) => {
    const id = ++stepRequestId;
    stepPendingRequests.set(id, { resolve, reject });
    getStepWorker().postMessage({ id, buffer }, [buffer]);
  });
}

// How far the user may dolly out, as a multiple of the framed distance.
const MAX_ZOOM_OUT = 8;

/**
 * Frame the camera on a bounding box.
 *
 * The previous heuristic was `maxDim * 1.8`, which ignores both the camera's
 * field of view and the viewport's aspect ratio. In a tall, narrow panel the
 * horizontal field of view is much narrower than the vertical one, so that
 * distance pushed the model into the middle of the frame with a screenful of
 * empty space above it. Solving the distance from the bounding *sphere*
 * against both fields of view fills the frame at any viewport shape.
 */
function fitCameraToBox(
  camera: THREE.PerspectiveCamera,
  controls: OrbitControls,
  box: THREE.Box3,
  plateDiagonal: number,
  padding = 1.15,
): void {
  const size = box.getSize(new THREE.Vector3());
  const center = box.getCenter(new THREE.Vector3());
  // Circumscribed sphere: conservative, so the model never crops on rotation.
  const radius = Math.max(size.length() / 2, 0.001);

  const vFov = THREE.MathUtils.degToRad(camera.fov);
  const hFov = 2 * Math.atan(Math.tan(vFov / 2) * camera.aspect);
  const distance = padding * Math.max(radius / Math.sin(vFov / 2), radius / Math.sin(hFov / 2));

  // Keep the established three-quarter view; only the distance changes.
  const direction = new THREE.Vector3(0.7, 0.5, 0.7).normalize();
  camera.position.copy(center).addScaledVector(direction, distance);

  // Zoom range relative to the framed distance. Without the upper bound the
  // wheel dollied straight through the far plane: five or six notches out and
  // the model, plate and grid all vanished, which reads as "zoom is broken".
  controls.minDistance = Math.max(radius * 0.05, 0.05);
  controls.maxDistance = distance * MAX_ZOOM_OUT;

  // Clip planes scaled to the subject, so a small model doesn't z-fight and a
  // large one isn't sliced by the far plane. The far plane has to cover the
  // whole dolly range plus the plate, whose diagonal dwarfs a small model.
  camera.near = Math.max(distance / 1000, 0.01);
  camera.far = controls.maxDistance + radius * 4 + plateDiagonal;
  camera.updateProjectionMatrix();

  controls.target.copy(center);
  controls.update();
}

interface BuildVolume {
  x: number;
  y: number;
  z: number;
}

// Module-level so the default keeps its identity: an inline default object is
// new on every render and, as an effect dependency, would rebuild the whole
// scene each time the component re-renders.
const DEFAULT_BUILD_VOLUME: BuildVolume = { x: 256, y: 256, z: 256 };

interface ModelViewerProps {
  url: string;
  fileType?: string;
  buildVolume?: BuildVolume;
  filamentColors?: string[];
  selectedPlateId?: number | null;
  className?: string;
  /** Keep source objects independently editable even when their gizmo is locked. */
  geometryEditing?: boolean;
  /** Opt into the per-instance rotation gizmo (Slice dialog only). */
  rotationEditing?: boolean;
  objectRotations?: ObjectRotationMap;
  /** Independent X/Y movement, locked separately from rotation. */
  positionEditing?: boolean;
  objectPositions?: ObjectPositionMap;
  interactionMode?: 'rotate' | 'move';
  selectedInstanceIndex?: number | null;
  onSelectInstance?: (index: number) => void;
  onObjectRotationChange?: (index: number, rotation: RotationAngles) => void;
  onObjectPositionChange?: (index: number, position: ObjectPosition) => void;
  onEditableObjectsChange?: (objects: EditableModelObject[]) => void;
  /** Called once with a 256px PNG of the first render — used by the file
   * manager to persist a thumbnail for formats the server cannot render
   * itself (STEP, #2976). */
  onSnapshot?: (blob: Blob) => void;
}

// Triangulated STEP shape as posted back by the step preview worker.
type StepMeshData = StepWorkerMesh;

interface MeshData {
  vertices: number[];
  triangles: number[];
  componentTransform?: THREE.Matrix4;
  extruder: number; // Per-mesh extruder index for coloring
  /** False for auxiliary volumes: visible, but absent from slicing bounds. */
  printable?: boolean;
}

// Keep in step with model_orientation.py's printed-placement filter. An
// explicit normal/custom part type wins over the 3MF object type; an unconfigured
// component uses the core 3MF default of type="model".
const NON_PRINTED_PART_TYPES = new Set(['modifier_part', 'negative_part', 'support_enforcer', 'support_blocker']);
const MAX_COMPONENT_DEPTH = 64;
// Keep in step with model_orientation.py's total expanded-placement budget.
const MAX_COMPONENT_PLACEMENTS = 20_000;
const YIELD_EVERY_N_COMPONENT_PLACEMENTS = 64;
// Thrown past MAX_COMPONENT_PLACEMENTS; the viewer shows it translated.
class ComponentLimitError extends Error {
  constructor() {
    super(`The 3MF exceeds the ${MAX_COMPONENT_PLACEMENTS.toLocaleString('en-US')}-component placement safety limit`);
    this.name = 'ComponentLimitError';
  }
}
function isPrintablePart(partType: string | null, objectType: string | null): boolean {
  return partType != null ? !NON_PRINTED_PART_TYPES.has(partType) : (objectType ?? 'model') === 'model';
}

interface ObjectData {
  id: string;
  meshes: MeshData[];
  defaultExtruder: number; // Default extruder for object (used if mesh doesn't have specific one)
  plateId?: number | null;
}

interface BuildItem {
  // Raw zero-based <build><item> position, including shared-object copies.
  instanceIndex: number;
  objectId: string;
  name: string | null;
  transform: THREE.Matrix4;
  extruder?: number; // Can override object's extruder
  plateId?: number | null;
}

interface Parsed3MFData {
  objects: Map<string, ObjectData>;
  buildItems: BuildItem[];
  plateBounds: Map<number, { minX: number; minY: number; maxX: number; maxY: number }>;
  plateOffsets: Map<number, { offsetX: number; offsetY: number }>;
}

// Yield to the browser event loop so the main thread can repaint, process
// user input (especially the modal's close button), and avoid the
// "page unresponsive" dialog while we crunch through large 3MFs in
// straight-line JS. setTimeout(_, 0) is sufficient — we don't need rAF
// here, the goal is just to surrender control so queued tasks run.
function nextTick(): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, 0));
}

// Yield once per N iterations of a hot loop. Picked so each batch is
// ~5-10 ms of work on a typical desktop — fine-grained enough to keep
// frames flowing, coarse enough not to drown the loop in setTimeout
// dispatch overhead. Adjust if profiling shows otherwise.
const YIELD_EVERY_N_VERTICES = 20000;
const YIELD_EVERY_N_TRIANGLES = 20000;

// Parse 3MF transform - keep in 3MF coordinate space (Z-up)
function parseTransform3MF(transformStr: string | null): THREE.Matrix4 {
  const matrix = new THREE.Matrix4();
  if (!transformStr) {
    return matrix; // Identity matrix
  }

  // 3MF stores an affine transform for row vectors. Transpose its linear
  // part for Three.js column vectors and put the translation in column four.
  const values = transformStr.trim().split(/\s+/).map(parseFloat);
  if (values.length >= 12) {
    matrix.set(
      values[0], values[3], values[6], values[9],
      values[1], values[4], values[7], values[10],
      values[2], values[5], values[8], values[11],
      0, 0, 0, 1
    );
  }
  return matrix;
}

async function parseMeshFromDoc(
  doc: Document,
  defaultExtruder = 0,
  printable = true,
  objectId?: string,
): Promise<MeshData[]> {
  const meshes: MeshData[] = [];
  const owner = objectId === undefined
    ? doc
    : Array.from(doc.getElementsByTagName('object'))
      .find(object => object.getAttribute('id') === objectId);
  const meshElements = owner === undefined
    ? []
    : objectId === undefined
      ? Array.from(owner.getElementsByTagName('mesh'))
      : Array.from(owner.children).filter(child => child.localName === 'mesh');

  for (let j = 0; j < meshElements.length; j++) {
    const meshEl = meshElements[j];
    const vertices: number[] = [];
    const triangles: number[] = [];

    const vertexElements = meshEl.getElementsByTagName('vertex');
    for (let k = 0; k < vertexElements.length; k++) {
      const v = vertexElements[k];
      vertices.push(
        parseFloat(v.getAttribute('x') || '0'),
        parseFloat(v.getAttribute('y') || '0'),
        parseFloat(v.getAttribute('z') || '0')
      );
      if (k > 0 && k % YIELD_EVERY_N_VERTICES === 0) {
        await nextTick();
      }
    }

    const triangleElements = meshEl.getElementsByTagName('triangle');
    for (let k = 0; k < triangleElements.length; k++) {
      const t = triangleElements[k];
      triangles.push(
        parseInt(t.getAttribute('v1') || '0'),
        parseInt(t.getAttribute('v2') || '0'),
        parseInt(t.getAttribute('v3') || '0')
      );
      if (k > 0 && k % YIELD_EVERY_N_TRIANGLES === 0) {
        await nextTick();
      }
    }

    if (vertices.length > 0 && triangles.length > 0) {
      meshes.push({ vertices, triangles, extruder: defaultExtruder, printable });
    }
  }
  return meshes;
}

function parsePlateIdFromAttributes(element: Element): number | null {
  const plateAttribute = Array.from(element.attributes).find((attr) => {
    const name = attr.name.toLowerCase();
    return (
      name === 'plate_id' ||
      name === 'plater_id' ||
      name === 'plateid' ||
      name === 'platerid' ||
      name.endsWith(':plate_id') ||
      name.endsWith(':plater_id')
    );
  });

  if (!plateAttribute?.value) return null;
  const parsed = Number.parseInt(plateAttribute.value, 10);
  return Number.isFinite(parsed) ? parsed : null;
}

async function parse3MF(arrayBuffer: ArrayBuffer): Promise<Parsed3MFData> {
  let zip: JSZip;
  try {
    zip = await JSZip.loadAsync(arrayBuffer);
  } catch {
    throw new Error('Unsupported file format');
  }
  const objects = new Map<string, ObjectData>();
  const buildItems: BuildItem[] = [];
  const plateBounds = new Map<number, { minX: number; minY: number; maxX: number; maxY: number }>();
  const plateOffsets = new Map<number, { offsetX: number; offsetY: number }>();
  const parser = new DOMParser();
  const modelFiles = new Map<string, Promise<Document | null>>();

  // Cache immutable document reads, including in-flight reads, for this parse
  // only. Visitors retain their own transforms, flags and cloned ancestry sets.
  function loadModelFile(path: string): Promise<Document | null> {
    // Normalize path (remove leading slash)
    const normalizedPath = path.startsWith('/') ? path.slice(1) : path;
    let modelFile = modelFiles.get(normalizedPath);
    if (!modelFile) {
      modelFile = (async () => {
        const file = zip.files[normalizedPath];
        if (!file) return null;
        const content = await file.async('string');
        return parser.parseFromString(content, 'application/xml');
      })();
      modelFiles.set(normalizedPath, modelFile);
    }
    return modelFile;
  }

  // Parse model_settings.config to get extruder assignments
  // Maps: object ID -> default extruder, and (object ID, part ID) -> part-specific extruder
  const extruderMapById = new Map<string, number>();
  const partExtruderMap = new Map<string, number>(); // Key: "objectId:partId"
  const partTypeMap = new Map<string, string>(); // Same root-object/direct-component key
  const objectNameById = new Map<string, string>();
  const plateAssignmentsByObjectId = new Map<string, Set<number>>();
  const plateAssignmentsByInstance = new Map<string, number>();
  const modelSettingsFile = zip.files['Metadata/model_settings.config'];
  if (modelSettingsFile) {
    try {
      const content = await modelSettingsFile.async('string');
      const doc = parser.parseFromString(content, 'application/xml');
      const objectElements = doc.getElementsByTagName('object');
      for (let i = 0; i < objectElements.length; i++) {
        const objEl = objectElements[i];
        const objectId = objEl.getAttribute('id');
        if (!objectId) continue;

        // Find object-level extruder + name
        const directMetadata = Array.from(objEl.children).filter(
          (el) => el.tagName === 'metadata' && el.getAttribute('key') === 'extruder'
        );
        if (directMetadata.length > 0) {
          const extruderVal = directMetadata[0].getAttribute('value');
          if (extruderVal) {
            extruderMapById.set(objectId, Math.max(0, parseInt(extruderVal, 10) - 1));
          }
        }

        const nameMetadata = Array.from(objEl.children).find(
          (el) => el.tagName === 'metadata' && el.getAttribute('key') === 'name'
        );
        const objectName = nameMetadata?.getAttribute('value');
        if (objectName) {
          objectNameById.set(objectId, objectName);
        }

        // Find part-level extruders
        const partElements = objEl.getElementsByTagName('part');
        for (let j = 0; j < partElements.length; j++) {
          const partEl = partElements[j];
          const partId = partEl.getAttribute('id');
          if (!partId) continue;
          // Bambu defaults a declared part without a subtype to a printed one.
          partTypeMap.set(`${objectId}:${partId}`, partEl.getAttribute('subtype') || 'normal_part');

          // Look for extruder in part's direct children
          const partMetadata = Array.from(partEl.children).filter(
            (el) => el.tagName === 'metadata' && el.getAttribute('key') === 'extruder'
          );
          if (partMetadata.length > 0) {
            const extruderVal = partMetadata[0].getAttribute('value');
            if (extruderVal) {
              partExtruderMap.set(`${objectId}:${partId}`, Math.max(0, parseInt(extruderVal, 10) - 1));
            }
          }
        }
      }

      // Parse plate -> object assignments
      const plateElements = doc.getElementsByTagName('plate');
      for (let i = 0; i < plateElements.length; i++) {
        const plateEl = plateElements[i];
        let plateId: number | null = null;
        const metadataElements = plateEl.getElementsByTagName('metadata');
        let plateOffsetX = 0;
        let plateOffsetY = 0;
        for (let j = 0; j < metadataElements.length; j++) {
          const metaEl = metadataElements[j];
          const key = metaEl.getAttribute('key');
          if (key === 'plater_id' || key === 'plate_id') {
            const value = metaEl.getAttribute('value');
            if (value) {
              const parsed = Number.parseInt(value, 10);
              if (Number.isFinite(parsed)) {
                plateId = parsed;
              }
            }
          } else if (key === 'pos_x') {
            const value = metaEl.getAttribute('value');
            const parsed = value ? Number.parseFloat(value) : Number.NaN;
            if (Number.isFinite(parsed)) {
              plateOffsetX = parsed;
            }
          } else if (key === 'pos_y') {
            const value = metaEl.getAttribute('value');
            const parsed = value ? Number.parseFloat(value) : Number.NaN;
            if (Number.isFinite(parsed)) {
              plateOffsetY = parsed;
            }
          }
        }
        if (plateId == null) continue;
        if (plateOffsetX !== 0 || plateOffsetY !== 0) {
          plateOffsets.set(plateId, { offsetX: plateOffsetX, offsetY: plateOffsetY });
        }

        const modelInstances = plateEl.getElementsByTagName('model_instance');
        for (let j = 0; j < modelInstances.length; j++) {
          const values = new Map<string, string>();
          for (const metaEl of Array.from(modelInstances[j].children)) {
            if (metaEl.tagName !== 'metadata') continue;
            const key = metaEl.getAttribute('key');
            const value = metaEl.getAttribute('value');
            if (key && value != null) values.set(key, value);
          }
          const objectId = values.get('object_id');
          if (!objectId) continue;
          const legacyPlates = plateAssignmentsByObjectId.get(objectId) ?? new Set<number>();
          legacyPlates.add(plateId);
          plateAssignmentsByObjectId.set(objectId, legacyPlates);
          const instanceId = Number.parseInt(values.get('instance_id') ?? '', 10);
          if (Number.isFinite(instanceId)) {
            // instance_id is the zero-based occurrence of this object ID in
            // the raw build list, not the build item's global index.
            plateAssignmentsByInstance.set(`${objectId}:${instanceId}`, plateId);
          }
        }
      }
    } catch {
      // Silently ignore model_settings.config parsing errors
    }
  }

  // Parse plate_*.json for plate assignments by object name (source-only / unsliced files)
  const plateAssignmentsByName = new Map<string, number | null>();
  const plateJsonNames = Object.keys(zip.files).filter(
    (name) => name.startsWith('Metadata/plate_') && name.endsWith('.json')
  );
  for (const name of plateJsonNames) {
    const match = name.match(/^Metadata\/plate_(\d+)\.json$/);
    if (!match) continue;
    const plateIndex = Number.parseInt(match[1], 10);
    if (!Number.isFinite(plateIndex)) continue;
    try {
      const payload = await zip.files[name].async('string');
      const json = JSON.parse(payload) as { bbox_objects?: Array<{ name?: string }>; bbox_all?: number[] };
      const objectsList = json.bbox_objects ?? [];
      for (const entry of objectsList) {
        if (entry?.name) {
          const previous = plateAssignmentsByName.get(entry.name);
          // A repeated object name can refer to more than one build item.
          // Equal assignments are safe; differing plates are ambiguous.
          plateAssignmentsByName.set(
            entry.name,
            previous === undefined || previous === plateIndex ? plateIndex : null,
          );
        }
      }
      if (Array.isArray(json.bbox_all) && json.bbox_all.length >= 4) {
        const [minX, minY, maxX, maxY] = json.bbox_all;
        if ([minX, minY, maxX, maxY].every((value) => Number.isFinite(value))) {
          plateBounds.set(plateIndex, { minX, minY, maxX, maxY });
        }
      }
    } catch {
      // Ignore plate json parsing errors
    }
  }

  // Find the main 3D model file
  const mainModelPath = Object.keys(zip.files).find(
    (name) => name === '3D/3dmodel.model' || name.endsWith('/3dmodel.model')
  );

  if (!mainModelPath) {
    // Fallback: try to find any .model file
    const anyModelPath = Object.keys(zip.files).find((name) => name.endsWith('.model'));
    if (anyModelPath) {
      const doc = await loadModelFile(anyModelPath);
      if (doc) {
        const meshes = await parseMeshFromDoc(doc, 0);
        if (meshes.length > 0) {
          objects.set('1', { id: '1', meshes, defaultExtruder: 0 });
        }
      }
    }
    return { objects, buildItems, plateBounds, plateOffsets };
  }

  const mainDoc = await loadModelFile(mainModelPath);
  if (!mainDoc) return { objects, buildItems, plateBounds, plateOffsets };

  // Per-parse state shared by direct and recursive references. Shared objects
  // must be expanded once per placement, so depth alone cannot bound DAG fan-out.
  let componentPlacementsSeen = 0;

  // A component's Bambu subtype applies only at that direct reference. Nested
  // generic components use their own object type, exactly as the backend's
  // recursive placement traversal does. Auxiliary meshes stay visible with
  // printable=false; they just cannot move the manual editor's printed bounds.
  async function collectExternalObject(
    doc: Document,
    objectId: string,
    extruder: number,
    partType: string | null,
    inheritedPrintable: boolean,
    ancestry: Set<Element>,
  ): Promise<MeshData[]> {
    componentPlacementsSeen += 1;
    if (componentPlacementsSeen > MAX_COMPONENT_PLACEMENTS) {
      throw new ComponentLimitError();
    }
    // Bound timer overhead as well as total work. Direct and nested placements
    // share this batching counter, so high fan-out still yields to the browser.
    if (componentPlacementsSeen % YIELD_EVERY_N_COMPONENT_PLACEMENTS === 0) {
      await nextTick();
    }
    const objectElement = Array.from(doc.getElementsByTagName('object'))
      .find(object => object.getAttribute('id') === objectId);
    if (!objectElement || ancestry.has(objectElement) || ancestry.size >= MAX_COMPONENT_DEPTH) return [];
    const printable = inheritedPrintable && isPrintablePart(partType, objectElement.getAttribute('type'));
    const meshes = await parseMeshFromDoc(doc, extruder, printable, objectId);
    const nextAncestry = new Set(ancestry).add(objectElement);

    for (const component of Array.from(objectElement.getElementsByTagName('component'))) {
      const childId = component.getAttribute('objectid');
      if (!childId) continue;
      const extPath = component.getAttribute('p:path')
        || component.getAttributeNS('http://schemas.microsoft.com/3dmanufacturing/production/2015/06', 'path');
      const childDoc = extPath ? await loadModelFile(extPath) : doc;
      if (!childDoc) continue;
      const children = await collectExternalObject(
        childDoc,
        childId,
        extruder,
        null,
        printable,
        nextAncestry,
      );
      const placement = parseTransform3MF(component.getAttribute('transform'));
      for (const child of children) {
        const componentTransform = placement.clone();
        if (child.componentTransform) componentTransform.multiply(child.componentTransform);
        meshes.push({ ...child, componentTransform });
      }
    }
    return meshes;
  }

  // Parse objects - Bambu Studio uses components to reference external files
  const objectElements = mainDoc.getElementsByTagName('object');
  for (let i = 0; i < objectElements.length; i++) {
    // Yield once per top-level object so the modal stays interactive
    // throughout the parse (#1412). Inner vertex/triangle/component
    // loops yield on their own. See nextTick() comment near the top.
    if (i > 0) {
      await nextTick();
    }
    const objEl = objectElements[i];
    const objectId = objEl.getAttribute('id');
    if (!objectId) continue;
    if (!objectNameById.has(objectId) && objEl.getAttribute('name')) {
      objectNameById.set(objectId, objEl.getAttribute('name')!);
    }

    const objectPlateId = parsePlateIdFromAttributes(objEl);

    // Get default extruder from model_settings.config map, falling back to attribute or default
    let defaultExtruder = extruderMapById.get(objectId) ?? -1;
    if (defaultExtruder < 0) {
      const extruderAttr = objEl.getAttribute('p:extruder') || objEl.getAttributeNS('http://schemas.microsoft.com/3dmanufacturing/production/2015/06', 'extruder') || '1';
      defaultExtruder = Math.max(0, parseInt(extruderAttr, 10) - 1);
    }

    const meshes: MeshData[] = [];

    // Check for direct mesh in this object
    const objMeshElements = objEl.getElementsByTagName('mesh');
    for (let j = 0; j < objMeshElements.length; j++) {
      const meshEl = objMeshElements[j];
      const vertices: number[] = [];
      const triangles: number[] = [];

      const vertexElements = meshEl.getElementsByTagName('vertex');
      for (let k = 0; k < vertexElements.length; k++) {
        const v = vertexElements[k];
        vertices.push(
          parseFloat(v.getAttribute('x') || '0'),
          parseFloat(v.getAttribute('y') || '0'),
          parseFloat(v.getAttribute('z') || '0')
        );
        if (k > 0 && k % YIELD_EVERY_N_VERTICES === 0) {
          await nextTick();
        }
      }

      const triangleElements = meshEl.getElementsByTagName('triangle');
      for (let k = 0; k < triangleElements.length; k++) {
        const t = triangleElements[k];
        triangles.push(
          parseInt(t.getAttribute('v1') || '0'),
          parseInt(t.getAttribute('v2') || '0'),
          parseInt(t.getAttribute('v3') || '0')
        );
        if (k > 0 && k % YIELD_EVERY_N_TRIANGLES === 0) {
          await nextTick();
        }
      }

      if (vertices.length > 0 && triangles.length > 0) {
        meshes.push({
          vertices,
          triangles,
          extruder: defaultExtruder,
          printable: isPrintablePart(null, objEl.getAttribute('type')),
        });
      }
    }

    // Check for component references (Bambu Studio style)
    const componentElements = objEl.getElementsByTagName('component');
    for (let j = 0; j < componentElements.length; j++) {
      // collectExternalObject yields in bounded batches of admitted placements.
      const compEl = componentElements[j];
      // p:path attribute contains the external file reference
      const extPath = compEl.getAttribute('p:path') || compEl.getAttributeNS('http://schemas.microsoft.com/3dmanufacturing/production/2015/06', 'path');
      // objectid in component corresponds to part id in model_settings
      const compObjectId = compEl.getAttribute('objectid');

      if (extPath) {
        const extDoc = await loadModelFile(extPath);
        if (extDoc) {
          // Look up per-part extruder, falling back to object's default
          const partKey = compObjectId ? `${objectId}:${compObjectId}` : null;
          const compExtruder = partKey ? (partExtruderMap.get(partKey) ?? defaultExtruder) : defaultExtruder;

          const partType = partKey ? (partTypeMap.get(partKey) ?? null) : null;
          const extMeshes = compObjectId == null
            ? []
            : await collectExternalObject(
              extDoc,
              compObjectId,
              compExtruder,
              partType,
              isPrintablePart(null, objEl.getAttribute('type')),
              new Set(),
            );

          const componentTransform = parseTransform3MF(compEl.getAttribute('transform'));
          for (const mesh of extMeshes) {
            const outerTransform = componentTransform.clone();
            if (mesh.componentTransform) outerTransform.multiply(mesh.componentTransform);
            meshes.push({ ...mesh, componentTransform: outerTransform });
          }
        }
      }
    }

    if (meshes.length > 0) {
      objects.set(objectId, { id: objectId, meshes, defaultExtruder, plateId: objectPlateId });
    }
  }

  // Parse build items (placement on build plate)
  const buildElements = mainDoc.getElementsByTagName('build');
  if (buildElements.length > 0) {
    const itemElements = buildElements[0].getElementsByTagName('item');
    const occurrencesByObjectId = new Map<string, number>();
    const totalOccurrences = new Map<string, number>();
    for (const itemEl of Array.from(itemElements)) {
      const objectId = itemEl.getAttribute('objectid');
      if (objectId) totalOccurrences.set(objectId, (totalOccurrences.get(objectId) ?? 0) + 1);
    }
    for (let i = 0; i < itemElements.length; i++) {
      const itemEl = itemElements[i];
      const objectId = itemEl.getAttribute('objectid');
      if (!objectId) continue;

      const instanceId = occurrencesByObjectId.get(objectId) ?? 0;
      occurrencesByObjectId.set(objectId, instanceId + 1);
      const transform = parseTransform3MF(itemEl.getAttribute('transform'));
      const itemPlateId = parsePlateIdFromAttributes(itemEl);
      const objectPlateId = objects.get(objectId)?.plateId ?? null;
      const legacyPlates = plateAssignmentsByObjectId.get(objectId);
      const unambiguousObjectPlateId = totalOccurrences.get(objectId) === 1 && legacyPlates?.size === 1
        ? [...legacyPlates][0]
        : null;
      const settingsPlateId = plateAssignmentsByInstance.get(`${objectId}:${instanceId}`)
        ?? unambiguousObjectPlateId
        ?? null;
      const objectName = objectNameById.get(objectId);
      const namePlateId = objectName ? plateAssignmentsByName.get(objectName) ?? null : null;
      buildItems.push({
        instanceIndex: i,
        objectId,
        name: objectName ?? null,
        transform,
        plateId: itemPlateId ?? settingsPlateId ?? objectPlateId ?? namePlateId ?? null,
      });
    }
  }

  return { objects, buildItems, plateBounds, plateOffsets };
}

function createGeometryFromMesh(mesh: MeshData, buildTransform?: THREE.Matrix4): THREE.BufferGeometry {
  const geometry = new THREE.BufferGeometry();
  const transform = new THREE.Matrix4();
  if (buildTransform) transform.copy(buildTransform);
  if (mesh.componentTransform) transform.multiply(mesh.componentTransform);

  const positions = new Float32Array(mesh.vertices.length);
  const vertex = new THREE.Vector3();
  for (let i = 0; i < mesh.vertices.length; i += 3) {
    vertex.fromArray(mesh.vertices, i).applyMatrix4(transform);
    // Rotate -90° about X: printer +Z is up and printer +Y points away.
    positions[i] = vertex.x;
    positions[i + 1] = vertex.z;
    positions[i + 2] = -vertex.y;
  }

  geometry.setAttribute('position', new THREE.BufferAttribute(positions, 3));
  geometry.setIndex(mesh.triangles);
  // The instance transform is baked into the vertices, so Three.js cannot
  // switch front-face winding itself for a mirrored build item or component.
  if (transform.determinant() < 0) {
    const index = geometry.getIndex()!;
    for (let i = 0; i < index.count; i += 3) {
      const second = index.getX(i + 1);
      index.setX(i + 1, index.getX(i + 2));
      index.setX(i + 2, second);
    }
  }

  // Compute normals
  geometry.computeVertexNormals();

  return geometry;
}

function disposeGroup(group: THREE.Group) {
  group.traverse((child) => {
    if (child instanceof THREE.Mesh) {
      child.geometry.dispose();
      if (Array.isArray(child.material)) {
        for (const material of child.material) {
          material.dispose();
        }
      } else {
        child.material.dispose();
      }
    }
  });
}

function buildModelGroup(
  parsedData: Parsed3MFData,
  selectedPlateId: number | null,
  filamentColors?: string[],
): THREE.Group {
  const { objects, buildItems } = parsedData;
  const group = new THREE.Group();

  // Create materials for each extruder color
  const getMaterial = (extruder: number): THREE.MeshStandardMaterial => {
    const defaultColor = '#00ae42';
    const colorStr = filamentColors?.[extruder] || defaultColor;
    // Convert hex color string to THREE.js color
    const color = new THREE.Color(colorStr);
    // Matte plastic against the scene's environment map. Phong lit only by
    // direct lights gave every same-facing surface an identical colour, which
    // is what flattened models into silhouettes. Roughness is high because
    // FDM prints are not glossy, but not 1.0 -- a little specular is what
    // makes layer-scale surface detail legible.
    return new THREE.MeshStandardMaterial({
      color,
      roughness: 0.62,
      metalness: 0.0,
      envMapIntensity: 0.55,
      flatShading: false,
    });
  };

  // Group geometries by extruder index (using per-mesh extruder)
  const geometriesByExtruder = new Map<number, THREE.BufferGeometry[]>();

  const hasPlateAssignments = buildItems.some((item) => item.plateId != null);
  const plateFilteredItems = selectedPlateId == null || !hasPlateAssignments
    ? buildItems
    : buildItems.filter((item) => item.plateId === selectedPlateId);
  const activeBuildItems = plateFilteredItems.length > 0 ? plateFilteredItems : buildItems;

  // If we have build items, use them for positioning
  if (activeBuildItems.length > 0) {
    for (const item of activeBuildItems) {
      const objectData = objects.get(item.objectId);
      if (!objectData) continue;

      for (const meshData of objectData.meshes) {
        // Use mesh's extruder, or item override, or object default
        const extruder = item.extruder ?? meshData.extruder;

        const geometry = createGeometryFromMesh(meshData, item.transform);

        if (!geometriesByExtruder.has(extruder)) {
          geometriesByExtruder.set(extruder, []);
        }
        geometriesByExtruder.get(extruder)!.push(geometry);
      }
    }
  } else {
    // Fallback: just add all objects without transforms
    for (const objectData of objects.values()) {
      for (const meshData of objectData.meshes) {
        // Use per-mesh extruder
        const extruder = meshData.extruder;
        const geometry = createGeometryFromMesh(meshData);
        if (!geometriesByExtruder.has(extruder)) {
          geometriesByExtruder.set(extruder, []);
        }
        geometriesByExtruder.get(extruder)!.push(geometry);
      }
    }
  }

  // Create meshes for each extruder group
  for (const [extruder, geometries] of geometriesByExtruder) {
    if (geometries.length === 0) continue;

    const mergedGeometry = geometries.length === 1
      ? geometries[0]
      : mergeGeometries(geometries, false);

    if (mergedGeometry) {
      const material = getMaterial(extruder);
      const mesh = new THREE.Mesh(mergedGeometry, material);
      mesh.castShadow = true;
      group.add(mesh);
    }

    // Dispose individual geometries if merged
    if (geometries.length > 1) {
      for (const geom of geometries) {
        geom.dispose();
      }
    }
  }

  return group;
}

/** Editing keeps one independently selectable group per original build item. */
function buildEditableModelGroup(
  parsedData: Parsed3MFData,
  selectedPlateId: number | null,
  filamentColors?: string[],
): THREE.Group {
  const root = new THREE.Group();
  const { objects, buildItems } = parsedData;
  const hasPlateAssignments = buildItems.some((item) => item.plateId != null);
  const filtered = selectedPlateId == null || !hasPlateAssignments
    ? buildItems
    : buildItems.filter((item) => item.plateId === selectedPlateId);
  const activeItems = filtered.length > 0 ? filtered : buildItems;

  for (const item of activeItems) {
    const objectData = objects.get(item.objectId);
    if (!objectData) continue;
    const instance = new THREE.Group();
    instance.userData.instanceIndex = item.instanceIndex;
    instance.userData.objectName = item.name;
    const geometryGroups = new Map<string, {
      extruder: number;
      printable: boolean;
      geometries: THREE.BufferGeometry[];
    }>();
    for (const meshData of objectData.meshes) {
      const extruder = item.extruder ?? meshData.extruder;
      const printable = meshData.printable !== false;
      const key = `${extruder}:${printable ? 'print' : 'auxiliary'}`;
      const geometry = createGeometryFromMesh(meshData, item.transform);
      const group = geometryGroups.get(key) ?? { extruder, printable, geometries: [] };
      group.geometries.push(geometry);
      geometryGroups.set(key, group);
    }
    for (const { extruder, printable, geometries } of geometryGroups.values()) {
      const material = new THREE.MeshStandardMaterial({
        color: new THREE.Color(filamentColors?.[extruder] || '#00ae42'),
        roughness: 0.62,
        metalness: 0,
        envMapIntensity: 0.55,
      });
      const merged = geometries.length === 1 ? geometries[0] : mergeGeometries(geometries, false);
      if (merged) {
        const mesh = new THREE.Mesh(merged, material);
        mesh.castShadow = true;
        mesh.userData.printable = printable;
        instance.add(mesh);
      }
      if (geometries.length > 1) for (const geometry of geometries) geometry.dispose();
    }
    root.add(instance);
  }
  return root;
}

function rotationInstanceBounds(instance: THREE.Group): THREE.Box3 {
  const printed = instanceBounds(instance, true);
  return printed.isEmpty() ? instanceBounds(instance) : printed;
}

/** Move each baked-world-space instance into a centre-pivoted local group. */
function prepareEditableInstances(root: THREE.Group): void {
  for (const child of root.children) {
    if (!(child instanceof THREE.Group)) continue;
    if (child.userData.instanceIndex == null) child.userData.instanceIndex = 0;
    // Match the backend's rotation input: modifiers, negative volumes and
    // support helpers remain visible but do not move the printed part's pivot
    // or its minimum-Z repair. A wholly auxiliary build item has no printable
    // rotation in the backend either; retain a finite display fallback here.
    const box = rotationInstanceBounds(child);
    const centre = box.getCenter(new THREE.Vector3());
    child.traverse((mesh) => {
      if (mesh instanceof THREE.Mesh) mesh.geometry.translate(-centre.x, -centre.y, -centre.z);
    });
    child.position.copy(centre);
    child.userData.rotationPivot = centre.clone();
    child.userData.originalMinY = box.min.y;
  }
}

function printableModelBounds(root: THREE.Group): THREE.Box3 {
  const visibleBox = new THREE.Box3().setFromObject(root);
  const printedBox = new THREE.Box3();
  let sawEditableInstance = false;
  for (const child of root.children) {
    if (!(child instanceof THREE.Group) || typeof child.userData.instanceIndex !== 'number') continue;
    sawEditableInstance = true;
    const bounds = instanceBounds(child, true);
    if (!bounds.isEmpty()) printedBox.union(bounds);
  }
  // STEP has no build-item groups; wholly auxiliary 3MF items use the same
  // finite display fallback as prepareEditableInstances.
  return !sawEditableInstance || printedBox.isEmpty() ? visibleBox : printedBox;
}

function applyManualTransforms(
  instance: THREE.Group,
  rotation: RotationAngles,
  position: ObjectPosition,
): void {
  const centre = (instance.userData.rotationPivot as THREE.Vector3).clone();
  centre.x += position.x;
  centre.z -= position.y;
  instance.position.copy(centre);
  instance.quaternion.copy(viewerQuaternion(rotation));
  const bounds = rotationInstanceBounds(instance);
  instance.position.y += (instance.userData.originalMinY as number) - bounds.min.y;
}

// One mesh per STEP shape so per-part colours survive; parts without a colour
// fall back to the same filament colour the STL path uses.
function buildStepGroup(meshes: StepMeshData[], filamentColors?: string[]): THREE.Group {
  const group = new THREE.Group();
  const fallback = filamentColors?.[0] || '#00ae42';
  for (const meshData of meshes) {
    const geometry = new THREE.BufferGeometry();
    geometry.setAttribute('position', new THREE.BufferAttribute(meshData.positions, 3));
    if (meshData.normals) {
      geometry.setAttribute('normal', new THREE.BufferAttribute(meshData.normals, 3));
    }
    if (meshData.indices) {
      geometry.setIndex(new THREE.BufferAttribute(meshData.indices, 1));
    }
    if (!meshData.normals) {
      geometry.computeVertexNormals();
    }
    // STEP is Z-up like STL; three.js is Y-up.
    geometry.rotateX(-Math.PI / 2);
    const color = meshData.color
      ? new THREE.Color(meshData.color[0], meshData.color[1], meshData.color[2])
      : new THREE.Color(fallback);
    const material = new THREE.MeshStandardMaterial({
      color,
      roughness: 0.62,
      metalness: 0.0,
      envMapIntensity: 0.55,
    });
    const mesh = new THREE.Mesh(geometry, material);
    mesh.castShadow = true;
    group.add(mesh);
  }
  return group;
}

export function ModelViewer({
  url,
  fileType,
  buildVolume = DEFAULT_BUILD_VOLUME,
  filamentColors,
  selectedPlateId = null,
  className = '',
  geometryEditing = false,
  positionEditing = false,
  objectPositions = {},
  interactionMode = 'rotate',
  rotationEditing = false,
  objectRotations = {},
  selectedInstanceIndex = null,
  onSelectInstance,
  onObjectRotationChange,
  onObjectPositionChange,
  onEditableObjectsChange,
  onSnapshot,
}: ModelViewerProps) {
  const editableGeometry = geometryEditing || rotationEditing || positionEditing;
  const { t } = useTranslation();
  const containerRef = useRef<HTMLDivElement>(null);
  const rendererRef = useRef<THREE.WebGLRenderer | null>(null);
  const sceneRef = useRef<THREE.Scene | null>(null);
  const cameraRef = useRef<THREE.PerspectiveCamera | null>(null);
  // Held so the environment map and its generator can be released on unmount;
  // a PMREM render target is GPU memory the garbage collector cannot reclaim.
  const pmremRef = useRef<THREE.PMREMGenerator | null>(null);
  const environmentRef = useRef<THREE.Texture | null>(null);
  const keyLightRef = useRef<THREE.DirectionalLight | null>(null);
  const shadowCatcherRef = useRef<THREE.Mesh | null>(null);
  const controlsRef = useRef<OrbitControls | null>(null);
  const modelGroupRef = useRef<THREE.Group | null>(null);
  const editableInstancesRef = useRef(new Map<number, THREE.Group>());
  const transformControlsRef = useRef<TransformControls | null>(null);
  const transformAttachedInstanceRef = useRef<THREE.Group | null>(null);
  const selectedInstanceIndexRef = useRef(selectedInstanceIndex);
  const transformDraggingRef = useRef(false);
  const onSelectInstanceRef = useRef(onSelectInstance);
  const onRotationChangeRef = useRef(onObjectRotationChange);
  const onPositionChangeRef = useRef(onObjectPositionChange);
  const onEditableObjectsChangeRef = useRef(onEditableObjectsChange);
  const plateRef = useRef<THREE.Mesh | null>(null);
  const gridRef = useRef<THREE.GridHelper | null>(null);
  // The last framed bounds, so Reset returns to the framed view rather than
  // a fixed camera pose that ignores where the model was placed.
  const fitBoxRef = useRef<THREE.Box3 | null>(null);
  // A stable bed: the default prop is a new object on every render, and the
  // bed may arrive after the model (#3813). The scene is built with the bed of
  // the moment and the bed effect below resizes it in place.
  const volumeKey = `${buildVolume.x}x${buildVolume.y}x${buildVolume.z}`;
  const volume = useMemo(
    () => ({ x: buildVolume.x, y: buildVolume.y, z: buildVolume.z }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [volumeKey],
  );
  const builtVolumeRef = useRef<BuildVolume | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  // The browser could not create a WebGL context (#3998): the preview says so
  // instead of the renderer's throw taking the whole page down.
  const [webglFailed, setWebglFailed] = useState(false);
  const [parsedData, setParsedData] = useState<Parsed3MFData | null>(null);
  const [stlGeometry, setStlGeometry] = useState<THREE.BufferGeometry | null>(null);
  const [stepMeshes, setStepMeshes] = useState<StepMeshData[] | null>(null);
  // Seconds spent converting a STEP file. A large export can take over a
  // minute in the OpenCascade worker, and a bare spinner for that long reads
  // as "nothing is happening" - so STEP loads say what they are doing and
  // show that time is passing.
  const [stepLoadSeconds, setStepLoadSeconds] = useState(0);
  const loadingType = (fileType || url.split('?')[0].split('.').pop() || '').toLowerCase();
  const isStepFile = loadingType === 'step' || loadingType === 'stp';
  useEffect(() => {
    if (!loading || !isStepFile) return;
    setStepLoadSeconds(0);
    const startedAt = Date.now();
    const timer = window.setInterval(() => {
      setStepLoadSeconds(Math.floor((Date.now() - startedAt) / 1000));
    }, 1000);
    return () => window.clearInterval(timer);
  }, [loading, isStepFile]);
  // Snapshot is a one-shot per loaded url; the callback lives in a ref so its
  // identity never retriggers the (expensive) scene effects.
  const snapshotSentRef = useRef(false);
  const onSnapshotRef = useRef(onSnapshot);
  useEffect(() => {
    onSnapshotRef.current = onSnapshot;
    selectedInstanceIndexRef.current = selectedInstanceIndex;
    onSelectInstanceRef.current = onSelectInstance;
    onRotationChangeRef.current = onObjectRotationChange;
    onPositionChangeRef.current = onObjectPositionChange;
    onEditableObjectsChangeRef.current = onEditableObjectsChange;
  });

  useEffect(() => {
    if (!containerRef.current) return;

    const container = containerRef.current;
    const width = container.clientWidth;
    const height = container.clientHeight;

    // Scene
    const scene = new THREE.Scene();
    scene.background = new THREE.Color(0x1a1a1a);
    sceneRef.current = scene;

    // Camera
    const camera = new THREE.PerspectiveCamera(45, width / height, 0.1, 10000);
    camera.position.set(150, 150, 150);
    cameraRef.current = camera;

    // Renderer. Throws when the browser cannot create a WebGL2 context
    // (hardware acceleration off, too many live contexts, ...) (#3998).
    let renderer: THREE.WebGLRenderer;
    try {
      renderer = new THREE.WebGLRenderer({ antialias: true });
    } catch (err) {
      console.error('3D preview: WebGL is unavailable', err);
      setWebglFailed(true);
      return;
    }
    renderer.setSize(width, height);
    // Cap the device pixel ratio: a 3x phone screen quadruples the fragment
    // load for no visible gain on a model this simple.
    renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
    // Filmic tone mapping keeps the bright side of a saturated filament colour
    // from clipping to white, which is what made every model read as flat paint.
    renderer.toneMapping = THREE.ACESFilmicToneMapping;
    // Deliberately below 1.0: RoomEnvironment is a bright white box, and
    // anything at or above unity clipped the lit side of a saturated
    // filament colour to white, draining the hue out of the model.
    renderer.toneMappingExposure = 0.85;
    renderer.shadowMap.enabled = true;
    renderer.shadowMap.type = THREE.PCFSoftShadowMap;
    container.appendChild(renderer.domElement);
    rendererRef.current = renderer;

    // Controls
    const controls = new OrbitControls(camera, renderer.domElement);
    controls.enableDamping = true;
    controls.dampingFactor = 0.05;
    controlsRef.current = controls;

    // Image-based lighting. A generated room gives the model a real light
    // environment -- soft gradients across curved surfaces, a hint of
    // reflection -- which is the single biggest difference between this and a
    // desktop slicer's viewport. Two directional lights on flat ambient could
    // never produce that; every surface facing the same way got the same
    // colour, so the model read as a flat silhouette.
    const pmrem = new THREE.PMREMGenerator(renderer);
    const environment = pmrem.fromScene(new RoomEnvironment(), 0.04);
    scene.environment = environment.texture;
    pmremRef.current = pmrem;
    environmentRef.current = environment.texture;

    // One key light on top, purely for the contact shadow and a highlight
    // direction; the environment supplies the fill.
    // Mostly overhead. An oblique key threw a long shadow across the whole
    // bed; a print sitting on a plate wants a contact shadow beneath it.
    const keyLight = new THREE.DirectionalLight(0xffffff, 0.75);
    keyLight.position.set(60, 260, 90);
    keyLight.castShadow = true;
    keyLight.shadow.mapSize.set(2048, 2048);
    keyLight.shadow.bias = -0.0005;
    keyLight.shadow.normalBias = 0.02;
    // Three's default shadow camera is a +/-5 unit box; on a 256mm bed the
    // model falls entirely outside it and no shadow is drawn at all.
    const shadowExtent = Math.max(volume.x, volume.y) * 0.75;
    keyLight.shadow.camera.left = -shadowExtent;
    keyLight.shadow.camera.right = shadowExtent;
    keyLight.shadow.camera.top = shadowExtent;
    keyLight.shadow.camera.bottom = -shadowExtent;
    keyLight.shadow.camera.near = 1;
    keyLight.shadow.camera.far = shadowExtent * 6;
    keyLight.shadow.camera.updateProjectionMatrix();
    scene.add(keyLight);
    keyLightRef.current = keyLight;

    builtVolumeRef.current = volume;
    // Grid - use the larger dimension for the grid size
    const gridSize = Math.max(volume.x, volume.y);
    const gridDivisions = Math.ceil(gridSize / 16);
    const gridHelper = new THREE.GridHelper(gridSize, gridDivisions, 0x444444, 0x333333);
    scene.add(gridHelper);
    gridRef.current = gridHelper;

    // Build plate indicator
    const plateGeometry = new THREE.PlaneGeometry(volume.x, volume.y);
    const plateMaterial = new THREE.MeshBasicMaterial({
      color: 0x00ae42,
      transparent: true,
      opacity: 0.15,
      side: THREE.DoubleSide,
    });
    const plate = new THREE.Mesh(plateGeometry, plateMaterial);
    plate.rotation.x = -Math.PI / 2;
    plate.position.y = -0.5; // Slightly below Y=0 so models sit on top
    scene.add(plate);
    plateRef.current = plate;

    // Dedicated shadow catcher just above the plate. The plate itself is an
    // unlit MeshBasicMaterial and cannot receive shadows; ShadowMaterial draws
    // nothing but the shadow, so the tinted plate shows through unchanged.
    // Without a contact shadow the model reads as pasted onto the background
    // rather than resting on the bed.
    const shadowCatcher = new THREE.Mesh(
      new THREE.PlaneGeometry(volume.x, volume.y),
      new THREE.ShadowMaterial({ opacity: 0.22 }),
    );
    shadowCatcher.rotation.x = -Math.PI / 2;
    shadowCatcher.position.y = -0.49;
    shadowCatcher.receiveShadow = true;
    scene.add(shadowCatcher);
    shadowCatcherRef.current = shadowCatcher;

    // Animation loop - keep it simple for reliability
    let animationId: number;
    const animate = () => {
      animationId = requestAnimationFrame(animate);
      controls.update();
      renderer.render(scene, camera);
    };
    animate();

    setLoading(true);
    setError(null);
    setParsedData(null);
    setStlGeometry(null);
    setStepMeshes(null);
    snapshotSentRef.current = false;
    let cancelled = false;
    const modelFetch = new AbortController();

    const normalizedType = (fileType || url.split('?')[0].split('.').pop() || '').toLowerCase();

    // Build auth headers for fetch
    const headers: HeadersInit = {};
    const token = getAuthToken();
    if (token) {
      headers['Authorization'] = `Bearer ${token}`;
    }

    const ignoreCancelledError = (err: unknown) => {
      if (cancelled || (err instanceof Error && err.name === 'AbortError')) return true;
      return false;
    };

    if (normalizedType === 'stl') {
      fetch(url, { headers, signal: modelFetch.signal })
        .then((res) => {
          if (!res.ok) throw new Error(t('modelViewer.errors.failedToLoad'));
          return res.arrayBuffer();
        })
        .then((buffer) => {
          if (cancelled) return;
          const loader = new STLLoader();
          const geometry = loader.parse(buffer);
          if (cancelled) {
            geometry.dispose();
            return;
          }
          geometry.computeVertexNormals();
          geometry.rotateX(-Math.PI / 2);
          setStlGeometry(geometry);
        })
        .catch((err) => {
          if (ignoreCancelledError(err)) return;
          setError(err.message);
          setLoading(false);
        });
    } else if (normalizedType === '3mf') {
      fetch(url, { headers, signal: modelFetch.signal })
        .then((res) => {
          if (!res.ok) throw new Error(t('modelViewer.errors.failedToLoad'));
          return res.arrayBuffer();
        })
        .then((buffer) => cancelled ? null : parse3MF(buffer))
        .then((parsed) => {
          if (!parsed || cancelled) return;
          if (parsed.objects.size === 0) {
            throw new Error(t('modelViewer.errors.noMeshes'));
          }
          setParsedData(parsed);
        })
        .catch((err) => {
          if (ignoreCancelledError(err)) return;
          setError(
            err instanceof ComponentLimitError
              ? t('modelViewer.errors.tooManyComponents', { limit: MAX_COMPONENT_PLACEMENTS.toLocaleString() })
              : err.message,
          );
          setLoading(false);
        });
    } else if (normalizedType === 'step' || normalizedType === 'stp') {
      // STEP has no three.js loader; triangulation happens in the dedicated
      // OpenCascade worker (#2976), off the UI thread.
      fetch(url, { headers, signal: modelFetch.signal })
        .then((res) => {
          if (!res.ok) throw new Error(t('modelViewer.errors.failedToLoad'));
          return res.arrayBuffer();
        })
        .then((buffer) => cancelled ? null : parseStepInWorker(buffer))
        .then((meshes) => {
          if (meshes && !cancelled) setStepMeshes(meshes);
        })
        .catch((err: Error) => {
          if (ignoreCancelledError(err)) return;
          // Worker rejections carry machine reasons; everything else already
          // is a translated message from the fetch step above.
          const message = err.message === 'no-meshes'
            ? t('modelViewer.errors.noMeshes')
            : err.message === 'error'
              ? t('modelViewer.errors.failedToLoad')
              : err.message;
          setError(message);
          setLoading(false);
        });
    } else {
      setError(t('modelViewer.errors.unsupportedFormat'));
      setLoading(false);
    }

    // Handle resize (window + container)
    const handleResize = () => {
      if (!container) return;
      const w = container.clientWidth;
      const h = container.clientHeight;
      if (w === 0 || h === 0) return;
      camera.aspect = w / h;
      camera.updateProjectionMatrix();
      renderer.setSize(w, h);
    };
    window.addEventListener('resize', handleResize);
    // Entering or leaving fullscreen resizes the container too; the observer
    // catches that, but only after layout — resizing on the event itself
    // avoids one frame drawn at the old aspect.
    document.addEventListener('fullscreenchange', handleResize);
    const resizeObserver = new ResizeObserver(() => {
      handleResize();
    });
    resizeObserver.observe(container);

    return () => {
      cancelled = true;
      modelFetch.abort();
      window.removeEventListener('resize', handleResize);
      document.removeEventListener('fullscreenchange', handleResize);
      resizeObserver.disconnect();
      cancelAnimationFrame(animationId);
      controls.dispose();
      // The environment map is a render target; disposing the renderer alone
      // leaves it allocated on the GPU, and this viewer is opened and closed
      // repeatedly from the file manager.
      environmentRef.current?.dispose();
      environmentRef.current = null;
      pmremRef.current?.dispose();
      pmremRef.current = null;
      scene.environment = null;
      renderer.dispose();
      container.removeChild(renderer.domElement);
      modelGroupRef.current = null;
      plateRef.current = null;
      gridRef.current = null;
      keyLightRef.current = null;
      shadowCatcherRef.current = null;
    };
      // The bed is read when the scene is built and kept up to date by the
    // effect below: a bed that arrives later (#3813) must not reload the model.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [url, fileType, t]);

  useEffect(() => {
    if (!editableGeometry) return;
    if (parsedData) {
      onEditableObjectsChangeRef.current?.(parsedData.buildItems.map((item) => ({
        instanceIndex: item.instanceIndex,
        name: item.name,
        plateId: item.plateId ?? null,
      })));
    } else if (stlGeometry) {
      onEditableObjectsChangeRef.current?.([{ instanceIndex: 0, name: null, plateId: null }]);
    } else {
      onEditableObjectsChangeRef.current?.([]);
    }
  }, [editableGeometry, parsedData, stlGeometry]);

  // --- The bed follows the build volume without reloading the model (#3813) --
  // Declared before the placement effect, which moves the new grid to the
  // plate centre in the same commit.
  useEffect(() => {
    const scene = sceneRef.current;
    if (!scene || builtVolumeRef.current === volume) return;
    builtVolumeRef.current = volume;
    const size = Math.max(volume.x, volume.y);
    const old = gridRef.current;
    const grid = new THREE.GridHelper(size, Math.ceil(size / 16), 0x444444, 0x333333);
    if (old) {
      grid.position.copy(old.position);
      scene.remove(old);
      old.geometry.dispose();
      (old.material as THREE.Material).dispose();
    }
    scene.add(grid);
    gridRef.current = grid;
    for (const mesh of [plateRef.current, shadowCatcherRef.current]) {
      if (!mesh) continue;
      mesh.geometry.dispose();
      mesh.geometry = new THREE.PlaneGeometry(volume.x, volume.y);
    }
    const light = keyLightRef.current;
    if (light) {
      const extent = size * 0.75;
      light.shadow.camera.left = -extent;
      light.shadow.camera.right = extent;
      light.shadow.camera.top = extent;
      light.shadow.camera.bottom = -extent;
      light.shadow.camera.far = extent * 6;
      light.shadow.camera.updateProjectionMatrix();
    }
  }, [volume]);

  useEffect(() => {
    if (!sceneRef.current || !cameraRef.current || !controlsRef.current) return;
    if (!parsedData && !stlGeometry && !stepMeshes) return;

    if (modelGroupRef.current) {
      transformControlsRef.current?.detach();
      editableInstancesRef.current.clear();
      sceneRef.current.remove(modelGroupRef.current);
      disposeGroup(modelGroupRef.current);
    }

    // STL and STEP are plain single models with no plate/build-item layout;
    // they share the same centre-on-plate placement below.
    const isPlainModel = !!stlGeometry || !!stepMeshes;
    const group = stlGeometry
      ? (() => {
          const materialColor = filamentColors?.[0] || '#00ae42';
          const material = new THREE.MeshStandardMaterial({
            color: new THREE.Color(materialColor),
            roughness: 0.62,
            metalness: 0.0,
            envMapIntensity: 0.55,
          });
          const mesh = new THREE.Mesh(stlGeometry, material);
          mesh.castShadow = true;
          const stlGroup = new THREE.Group();
          if (editableGeometry) {
            // Editing needs an indexed pivot Group just like a 3MF build item;
            // the ordinary preview keeps its original lightweight Mesh shape.
            const instance = new THREE.Group();
            instance.userData.instanceIndex = 0;
            instance.add(mesh);
            stlGroup.add(instance);
          } else {
            stlGroup.add(mesh);
          }
          return stlGroup;
        })()
      : stepMeshes
        ? buildStepGroup(stepMeshes, filamentColors)
        : editableGeometry
          ? buildEditableModelGroup(parsedData!, selectedPlateId ?? null, filamentColors)
          : buildModelGroup(parsedData!, selectedPlateId ?? null, filamentColors);
    if (editableGeometry && (parsedData || stlGeometry)) prepareEditableInstances(group);
    editableInstancesRef.current.clear();
    if (editableGeometry) {
      for (const child of group.children) {
        if (child instanceof THREE.Group && typeof child.userData.instanceIndex === 'number') {
          editableInstancesRef.current.set(child.userData.instanceIndex, child);
        }
      }
    }
    modelGroupRef.current = group;
    sceneRef.current.add(group);

    // Get bounding box to position model
    const box = new THREE.Box3().setFromObject(group);
    const center = box.getCenter(new THREE.Vector3());

    // Always place printed geometry on the build plate (Y=0). Auxiliary
    // volumes can extend below it without changing the slicer's pivot/lift.
    const placementBox = editableGeometry ? printableModelBounds(group) : box;
    group.position.y = -placementBox.min.y;

    const selectedPlateBounds = (!isPlainModel && selectedPlateId != null && parsedData!.buildItems.length > 0)
      ? parsedData!.plateBounds.get(selectedPlateId)
      : undefined;
    const selectedPlateOffset = (!isPlainModel && selectedPlateId != null)
      ? parsedData!.plateOffsets.get(selectedPlateId)
      : undefined;
    const plateCenterX = volume.x / 2;
    const plateCenterZ = volume.y / 2;

    if (selectedPlateBounds) {
      // Printer minimum Y is the front edge: maximum Z in the viewer.
      group.position.x = selectedPlateBounds.minX - box.min.x;
      group.position.z = volume.y - selectedPlateBounds.minY - box.max.z;
    } else if (selectedPlateOffset && parsedData!.buildItems.length > 0) {
      group.position.x = plateCenterX - selectedPlateOffset.offsetX;
      group.position.z = plateCenterZ + selectedPlateOffset.offsetY;
    } else if (isPlainModel || parsedData!.buildItems.length === 0 || selectedPlateId != null) {
      group.position.x = plateCenterX - center.x;
      group.position.z = plateCenterZ - center.z;
    } else {
      // The printer origin is the front-left corner of the displayed bed.
      group.position.z = volume.y;
    }

    if (plateRef.current) {
      plateRef.current.position.x = plateCenterX;
      plateRef.current.position.z = plateCenterZ;
    }

    if (gridRef.current) {
      gridRef.current.position.x = plateCenterX;
      gridRef.current.position.z = plateCenterZ;
    }

    // Follows the plate, or the shadow lands on empty space beside the bed.
    if (shadowCatcherRef.current) {
      shadowCatcherRef.current.position.x = plateCenterX;
      shadowCatcherRef.current.position.z = plateCenterZ;
    }

    // Recalculate bounding box after positioning
    const finalBox = new THREE.Box3().setFromObject(group);

    // Adjust camera to fit model
    fitBoxRef.current = finalBox;
    fitCameraToBox(cameraRef.current, controlsRef.current, finalBox, Math.hypot(volume.x, volume.y));

    setLoading(false);

    // One-shot snapshot of the first framed render (#2976). Rendering
    // explicitly right before reading the canvas keeps the WebGL buffer
    // valid without preserveDrawingBuffer.
    if (onSnapshotRef.current && !snapshotSentRef.current) {
      snapshotSentRef.current = true;
      requestAnimationFrame(() => {
        const renderer = rendererRef.current;
        const scene = sceneRef.current;
        const camera = cameraRef.current;
        if (!renderer || !scene || !camera) return;
        try {
          renderer.render(scene, camera);
          const source = renderer.domElement;
          const size = 256;
          const side = Math.min(source.width, source.height);
          const target = document.createElement('canvas');
          target.width = size;
          target.height = size;
          const ctx = target.getContext('2d');
          if (!ctx) return;
          ctx.drawImage(source, (source.width - side) / 2, (source.height - side) / 2, side, side, 0, 0, size, size);
          target.toBlob((blob) => {
            if (blob) onSnapshotRef.current?.(blob);
          }, 'image/png');
        } catch {
          // Snapshot is best-effort; the preview itself already rendered.
        }
      });
    }
  }, [parsedData, stlGeometry, stepMeshes, selectedPlateId, filamentColors, volume, editableGeometry]);

  // Numeric edits are separate from geometry loading: changing an angle must
  // move a group, never reparse a model or rebuild the renderer.
  useEffect(() => {
    if (!editableGeometry || transformDraggingRef.current) return;
    for (const [index, instance] of editableInstancesRef.current) {
      applyManualTransforms(
        instance,
        objectRotations[index] ?? ZERO_ROTATION,
        objectPositions[index] ?? ZERO_POSITION,
      );
      instance.traverse((child) => {
        if (child instanceof THREE.Mesh && child.material instanceof THREE.MeshStandardMaterial) {
          child.material.emissive.set(index === selectedInstanceIndex ? '#17452b' : '#000000');
        }
      });
    }
    if (modelGroupRef.current) {
      fitBoxRef.current = new THREE.Box3().setFromObject(modelGroupRef.current);
    }
    const transform = transformControlsRef.current;
    const selected = selectedInstanceIndex == null
      ? undefined
      : editableInstancesRef.current.get(selectedInstanceIndex);
    if (transform && selected) {
      transformAttachedInstanceRef.current = selected;
      transform.attach(selected);
    } else {
      transformAttachedInstanceRef.current = null;
      transform?.detach();
    }
  }, [
    editableGeometry,
    objectRotations,
    objectPositions,
    selectedInstanceIndex,
    parsedData,
    stlGeometry,
    selectedPlateId,
    filamentColors,
    volume,
  ]);

  useEffect(() => {
    if (!(rotationEditing || positionEditing)) return;
    const scene = sceneRef.current;
    const camera = cameraRef.current;
    const renderer = rendererRef.current;
    const orbit = controlsRef.current;
    if (!scene || !camera || !renderer || !orbit) return;

    const transform = new TransformControls(camera, renderer.domElement);
    transformControlsRef.current = transform;
    const effectiveMode = rotationEditing ? interactionMode : 'move';
    transform.setMode(effectiveMode === 'move' ? 'translate' : 'rotate');
    transform.setSpace('world');
    transform.setRotationSnap(THREE.MathUtils.degToRad(1));
    if (effectiveMode === 'move') transform.setTranslationSnap(1);
    // Never move printer Z: the up/down axis in the viewport (Y) stays
    // excluded, so only the build-plate X/Z directions are draggable.
    transform.showY = effectiveMode === 'rotate';
    const helper = transform.getHelper();
    scene.add(helper);
    const initialSelected = selectedInstanceIndexRef.current == null
      ? undefined
      : editableInstancesRef.current.get(selectedInstanceIndexRef.current);
    if (initialSelected) {
      transformAttachedInstanceRef.current = initialSelected;
      transform.attach(initialSelected);
    }

    const synchronizeRotation = () => {
      const instance = transformAttachedInstanceRef.current ?? undefined;
      const index = instance?.userData.instanceIndex;
      if (!instance || typeof index !== 'number') return;
      const bounds = rotationInstanceBounds(instance);
      instance.position.y += (instance.userData.originalMinY as number) - bounds.min.y;
      if (effectiveMode === 'move') {
        const pivot = instance.userData.rotationPivot as THREE.Vector3;
        onPositionChangeRef.current?.(index, {
          x: instance.position.x - pivot.x,
          y: pivot.z - instance.position.z,
        });
      } else if (rotationEditing) {
        onRotationChangeRef.current?.(index, anglesFromViewerQuaternion(instance.quaternion));
      }
      if (modelGroupRef.current) fitBoxRef.current = new THREE.Box3().setFromObject(modelGroupRef.current);
    };
    const onDraggingChanged = (event: { value: unknown }) => {
      transformDraggingRef.current = Boolean(event.value);
      orbit.enabled = !transformDraggingRef.current;
      if (!transformDraggingRef.current) synchronizeRotation();
    };
    transform.addEventListener('dragging-changed', onDraggingChanged);
    transform.addEventListener('objectChange', synchronizeRotation);

    const raycaster = new THREE.Raycaster();
    const pointer = new THREE.Vector2();
    const onPointerDown = (event: PointerEvent) => {
      if (event.button !== 0 || transformDraggingRef.current || transform.axis) return;
      const rect = renderer.domElement.getBoundingClientRect();
      if (rect.width === 0 || rect.height === 0) return;
      pointer.set(
        ((event.clientX - rect.left) / rect.width) * 2 - 1,
        -((event.clientY - rect.top) / rect.height) * 2 + 1,
      );
      raycaster.setFromCamera(pointer, camera);
      const root = modelGroupRef.current;
      if (!root) return;
      const hit = raycaster.intersectObject(root, true)[0];
      if (!hit) return;
      let current: THREE.Object3D | null = hit.object;
      while (current && current !== root) {
        const index = current.userData.instanceIndex;
        if (typeof index === 'number') {
          onSelectInstanceRef.current?.(index);
          break;
        }
        current = current.parent;
      }
    };
    renderer.domElement.addEventListener('pointerdown', onPointerDown);

    return () => {
      renderer.domElement.removeEventListener('pointerdown', onPointerDown);
      transform.removeEventListener('dragging-changed', onDraggingChanged);
      transform.removeEventListener('objectChange', synchronizeRotation);
      transform.detach();
      scene.remove(helper);
      transform.dispose();
      transformControlsRef.current = null;
      transformAttachedInstanceRef.current = null;
      transformDraggingRef.current = false;
      orbit.enabled = true;
    };
  }, [rotationEditing, positionEditing, interactionMode, url, fileType]);

  const resetView = () => {
    const camera = cameraRef.current;
    const controls = controlsRef.current;
    if (!camera || !controls) return;
    if (fitBoxRef.current) {
      fitCameraToBox(camera, controls, fitBoxRef.current, Math.hypot(volume.x, volume.y));
    } else {
      camera.position.set(150, 150, 150);
      controls.target.set(0, 50, 0);
      controls.update();
    }
  };

  // Dolly along the view axis, like the wheel. Scaling the camera position
  // itself measured from the world origin, not from the orbit target at the
  // plate centre, so each press also slid the model sideways.
  const zoom = (factor: number) => {
    const camera = cameraRef.current;
    const controls = controlsRef.current;
    if (!camera || !controls) return;
    const offset = camera.position.clone().sub(controls.target);
    const distance = Math.min(controls.maxDistance, Math.max(controls.minDistance, offset.length() * factor));
    camera.position.copy(controls.target).addScaledVector(offset.normalize(), distance);
    controls.update();
  };

  return (
    <div className={`relative ${className}`}>
      <div ref={containerRef} className="w-full h-full min-h-[400px]" />

      {loading && !webglFailed && (
        <div className="absolute inset-0 flex flex-col items-center justify-center gap-3 bg-bambu-dark/80 px-6 text-center">
          <Loader2 className="w-8 h-8 text-bambu-green animate-spin" />
          {isStepFile && (
            <div role="status" className="space-y-1">
              <p className="text-sm text-white tabular-nums">
                {t('modelViewer.stepConverting', { seconds: stepLoadSeconds })}
              </p>
              <p className="text-xs text-bambu-gray">{t('modelViewer.stepSlowHint')}</p>
            </div>
          )}
        </div>
      )}

      {webglFailed ? (
        <div className="absolute inset-0 flex items-center justify-center bg-bambu-dark/80 px-6 text-center">
          <p role="alert" className="text-red-400">
            {t('modelViewer.webglUnavailable')}
          </p>
        </div>
      ) : (
        error && (
          <div className="absolute inset-0 flex items-center justify-center bg-bambu-dark/80">
            <p className="text-red-400">{error}</p>
          </div>
        )
      )}

      {!loading && !error && !webglFailed && (
        <div className="absolute bottom-4 right-4 flex gap-2">
          <Button variant="secondary" size="sm" onClick={() => zoom(0.8)}>
            <ZoomIn className="w-4 h-4" />
          </Button>
          <Button variant="secondary" size="sm" onClick={() => zoom(1.25)}>
            <ZoomOut className="w-4 h-4" />
          </Button>
          <Button variant="secondary" size="sm" onClick={resetView}>
            <RotateCcw className="w-4 h-4" />
          </Button>
        </div>
      )}
    </div>
  );
}
