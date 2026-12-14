import { useEffect, type RefObject } from 'react';
import * as THREE from 'three';
import type { OrbitControls } from 'three/examples/jsm/controls/OrbitControls.js';
import { moveAtTime, type PrintPlayback } from '../lib/printPlayback';
import { createPrintPlaybackTimeline, type LivePrintPlayback } from '../lib/printPlaybackTimeline';
import { motionProgress } from '../lib/printMotionTiming';
import { makeToolpath, type LayerDetail } from '../lib/vendor/toolpathRenderer.js';

const CACHE_SEGMENTS = 16384;
const MAX_CACHE_PIXELS = 4 * 1024 * 1024;

export interface ToolpathScene {
  scene: THREE.Scene;
  renderer: THREE.WebGLRenderer;
  camera: THREE.PerspectiveCamera;
  controls: OrbitControls;
}

export interface PlaybackControls {
  current: RefObject<{ live?: LivePrintPlayback; playing: boolean; speed: number; minimized: boolean; layerDetail: LayerDetail }>;
  slider: RefObject<HTMLInputElement | null>;
  controller: RefObject<{ wake: () => void; resize: () => void; seek: (fraction: number) => void; resetView: () => void } | null>;
  onCompleted: () => void;
}

export function usePrintPlaybackScene(
  sceneRef: RefObject<ToolpathScene | null>,
  path: PrintPlayback | undefined,
  playback: PlaybackControls | undefined,
) {
  useEffect(() => {
    const viewport = sceneRef.current;
    if (!viewport || !path || !playback) return;
    const { scene, camera, controls, renderer } = viewport;
    const { current, controller, slider, onCompleted } = playback;
    const group = new THREE.Group();
    group.rotation.x = -Math.PI / 2;
    scene.add(group);
    const model = makeToolpath(THREE, path.model, { smoothDistantLayers: true });
    const printed = model.mesh as THREE.Mesh<THREE.InstancedBufferGeometry>;
    group.add(printed);
    const bounds = new THREE.Box3(
      new THREE.Vector3(...path.model.bbox.min), new THREE.Vector3(...path.model.bbox.max),
    );
    const center = bounds.getCenter(new THREE.Vector3());
    const size = bounds.getSize(new THREE.Vector3());
    const extent = Math.max(size.x, size.y, size.z, 15);
    const sceneLight = new THREE.HemisphereLight(0xffffff, 0x776b5e, 2.4);
    sceneLight.position.set(-2, -3, 5);
    scene.add(sceneLight);
    const beadGeometry = new THREE.BoxGeometry(1, 1, 1);
    beadGeometry.rotateY(Math.PI / 4);
    beadGeometry.scale(Math.SQRT1_2, 1, Math.SQRT1_2);
    const beadMaterial = new THREE.MeshLambertMaterial();
    const bead = new THREE.Mesh(beadGeometry, beadMaterial);
    group.add(bead);

    const head = new THREE.Group();
    const headSize = THREE.MathUtils.clamp(extent * 0.047, 2, 5);
    const tip = new THREE.Mesh(new THREE.CylinderGeometry(headSize * 0.12, headSize * 0.025, headSize * 0.45, 12),
      new THREE.MeshStandardMaterial({ color: 0xffbd66, metalness: 0.25, roughness: 0.45 }));
    tip.rotation.x = Math.PI / 2;
    tip.position.z = 0.225 * headSize;
    const block = new THREE.Mesh(new THREE.BoxGeometry(headSize * 0.62, headSize * 0.48, headSize * 0.36),
      new THREE.MeshStandardMaterial({ color: 0x4c5258, roughness: 0.8 }));
    block.position.z = headSize * 0.63;
    const shroud = new THREE.Mesh(new THREE.BoxGeometry(headSize, headSize * 0.74, headSize * 0.52),
      new THREE.MeshStandardMaterial({ color: 0xd9dddf, roughness: 0.75 }));
    shroud.position.z = headSize * 1.07;
    head.add(tip, block, shroud);
    group.add(head);

    controls.minDistance = extent * 0.15;
    controls.maxDistance = extent * 6;
    center.set(center.x, center.z, -center.y);
    const viewDirection = new THREE.Vector3(0.7, 0.5, 0.7).normalize();
    const up = new THREE.Vector3(0, 0, 1);
    const headStart = new THREE.Vector3();
    const forward = new THREE.Vector3();
    const right = new THREE.Vector3();
    const normal = new THREE.Vector3();
    const basis = new THREE.Matrix4();
    const { seconds, moves, motion, dwells, extrusionEnd, model: { hwa, segIndex } } = path;
    const lastMove = seconds.length - 1;
    const timeline = createPrintPlaybackTimeline(path);
    let drawnPosition = NaN;
    let frame = 0;
    let previous = 0;
    let dirty = true;
    let viewAdjusted = false;
    let cachedSegments = 0;
    let cachedDetailedLayer = -1;
    let drawnLayerDetail: LayerDetail = 'auto';
    const cachedView = new THREE.Matrix4();
    const cachedProjection = new THREE.Matrix4();
    const bufferSize = new THREE.Vector2();
    const cacheScene = new THREE.Scene();
    // The target stores the raw toolpath colors that will be copied to the
    // canvas, so clear it with the canvas's sRGB background as well.
    cacheScene.background = scene.background instanceof THREE.Color
      ? scene.background.clone().convertLinearToSRGB()
      : scene.background;
    const cacheGroup = new THREE.Group();
    cacheGroup.rotation.copy(group.rotation);
    cacheScene.add(cacheGroup);
    const compositeScene = new THREE.Scene();
    const compositeCamera = new THREE.Camera();
    const compositeGeometry = new THREE.PlaneGeometry(2, 2);
    const compositeMaterial = new THREE.RawShaderMaterial({
      glslVersion: THREE.GLSL3,
      depthFunc: THREE.AlwaysDepth,
      uniforms: { cachedColor: { value: null }, cachedDepth: { value: null } },
      vertexShader: `
        precision highp float;
        in vec3 position;
        void main() { gl_Position = vec4(position.xy, 0.0, 1.0); }
      `,
      fragmentShader: `
        precision highp float;
        uniform sampler2D cachedColor;
        uniform sampler2D cachedDepth;
        out vec4 color;
        void main() {
          ivec2 pixel = ivec2(gl_FragCoord.xy);
          color = texelFetch(cachedColor, pixel, 0);
          gl_FragDepth = texelFetch(cachedDepth, pixel, 0).r;
        }
      `,
    });
    const composite = new THREE.Mesh(compositeGeometry, compositeMaterial);
    composite.frustumCulled = false;
    compositeScene.add(composite);
    let cache: THREE.WebGLRenderTarget | undefined;

    function render(extrusions: number, detailedLayer: number) {
      const { x: width, y: height } = renderer.getDrawingBufferSize(bufferSize);
      const prefix = Math.floor(extrusions / CACHE_SEGMENTS) * CACHE_SEGMENTS;
      model.setDetailedLayer(detailedLayer);
      if (!prefix || width * height > MAX_CACHE_PIXELS) {
        model.setSegmentRange(0, extrusions);
        renderer.render(scene, camera);
        return;
      }

      camera.updateMatrixWorld();
      const resized = cache?.width !== width || cache?.height !== height;
      if (!cache) {
        cache = new THREE.WebGLRenderTarget(width, height, {
          depthTexture: new THREE.DepthTexture(width, height, THREE.UnsignedIntType),
          minFilter: THREE.NearestFilter,
          magFilter: THREE.NearestFilter,
        });
        compositeMaterial.uniforms.cachedColor.value = cache.texture;
        compositeMaterial.uniforms.cachedDepth.value = cache.depthTexture;
      } else if (resized) {
        cache.setSize(width, height);
      }
      // Only a prefix that reaches the top layer can contain its detailed shading.
      const prefixDetailedLayer = segIndex[(prefix - 1) * 4 + 1] === detailedLayer ? detailedLayer : -1;
      if (resized || prefix !== cachedSegments || prefixDetailedLayer !== cachedDetailedLayer || !cachedView.equals(camera.matrixWorld) ||
        !cachedProjection.equals(camera.projectionMatrix)) {
        // Keep the depth so the printed prefix still occludes the nozzle
        // and newly deposited segments from every camera angle.
        cacheGroup.add(printed);
        model.setSegmentRange(0, prefix);
        renderer.setRenderTarget(cache);
        renderer.render(cacheScene, camera);
        renderer.setRenderTarget(null);
        group.add(printed);
        cachedSegments = prefix;
        cachedDetailedLayer = prefixDetailedLayer;
        cachedView.copy(camera.matrixWorld);
        cachedProjection.copy(camera.projectionMatrix);
      }
      renderer.render(compositeScene, compositeCamera);
      model.setSegmentRange(prefix, extrusions);
      const background = scene.background;
      renderer.autoClear = false;
      scene.background = null;
      renderer.render(scene, camera);
      scene.background = background;
      renderer.autoClear = true;
    }

    function resetView() {
      viewAdjusted = false;
      const vertical = THREE.MathUtils.degToRad(camera.fov / 2);
      const horizontal = Math.atan(Math.tan(vertical) * camera.aspect);
      const radius = Math.max(size.length() / 2, 7.5);
      const distance = radius / Math.sin(Math.min(vertical, horizontal)) * 1.07;
      controls.target.copy(center);
      camera.position.copy(center).addScaledVector(viewDirection, distance);
      controls.update();
      redraw();
    }

    function onOrbit() {
      viewAdjusted = true;
    }

    function wake() {
      if (!frame && !document.hidden && !current.current.minimized) frame = requestAnimationFrame(tick);
    }

    function redraw() {
      dirty = true;
      if (current.current.minimized) {
        cancelAnimationFrame(frame);
        frame = 0;
        previous = 0;
        return;
      }
      wake();
    }

    function tick(now: number) {
      frame = 0;
      const { live: telemetry, playing, speed, layerDetail } = current.current;
      if (!dirty && previous && now - previous < 30) {
        wake();
        return;
      }
      const elapsed = previous ? (now - previous) / 1000 : 0;
      previous = now;
      const { position, layer, animate, completed } = telemetry
        ? timeline.live(telemetry, elapsed, Date.now())
        : timeline.replay({ playing, speed }, Math.min(elapsed, 0.25));
      if (completed) onCompleted();

      if (layerDetail !== drawnLayerDetail) {
        model.setLayerDetail(layerDetail);
        drawnLayerDetail = layerDetail;
        cachedSegments = 0;
        dirty = true;
      }

      if (dirty || position !== drawnPosition) {
        const move = moveAtTime(seconds, position);
        const extrusions = extrusionEnd[move];
        const index = Math.min(move, lastMove - 1) * 6;
        const ratio = move === lastMove ? 1 : motionProgress(
          Math.max(0, (position - seconds[move] - dwells[move]) / (seconds[move + 1] - seconds[move] - dwells[move])),
          motion[move],
        );
        head.visible = position < timeline.end && (!telemetry || layer > 0 &&
          (telemetry.state === 'running' || telemetry.state === 'paused'));
        headStart.fromArray(moves, index);
        head.position.fromArray(moves, index + 3).lerp(headStart, 1 - ratio);
        bead.visible = move < lastMove && extrusionEnd[move + 1] > extrusions && ratio > 0;
        if (bead.visible) {
          const length = head.position.distanceTo(headStart);
          const firstVertex = segIndex[extrusions * 4] * 4;
          const height = hwa[firstVertex];
          const width = hwa[firstVertex + 1];
          forward.subVectors(head.position, headStart).normalize();
          right.crossVectors(forward, up);
          if (right.lengthSq() < 1e-8) right.set(1, 0, 0);
          else right.normalize();
          normal.crossVectors(right, forward);
          bead.quaternion.setFromRotationMatrix(basis.makeBasis(right, forward, normal));
          bead.scale.set(width, length, height);
          bead.position.copy(headStart).lerp(head.position, 0.5);
          bead.position.z -= height / 2;
          beadMaterial.color.setHex(hwa[firstVertex + 3]);
        }
        if (slider.current) slider.current.value = String(position / timeline.end);
        const detailedLayer = layerDetail === 'auto' && extrusions > 0 ? segIndex[(extrusions - 1) * 4 + 1] : -1;
        render(extrusions, detailedLayer);
        dirty = false;
        drawnPosition = position;
      }
      if (animate) wake();
      else previous = 0;
    }

    const onVisibilityChange = () => {
      if (document.hidden) {
        cancelAnimationFrame(frame);
        frame = 0;
        previous = 0;
      } else {
        redraw();
      }
    };
    controller.current = {
      wake: redraw,
      resize: () => viewAdjusted ? redraw() : resetView(),
      seek: (fraction) => {
        timeline.seek(fraction);
        redraw();
      },
      resetView,
    };
    controls.addEventListener('start', onOrbit);
    controls.addEventListener('change', redraw);
    document.addEventListener('visibilitychange', onVisibilityChange);
    resetView();
    return () => {
      controller.current = null;
      cancelAnimationFrame(frame);
      document.removeEventListener('visibilitychange', onVisibilityChange);
      controls.removeEventListener('change', redraw);
      controls.removeEventListener('start', onOrbit);
      cache?.dispose();
      compositeGeometry.dispose();
      compositeMaterial.dispose();
      model.dispose();
      scene.remove(group, sceneLight);
      beadGeometry.dispose();
      beadMaterial.dispose();
      for (const part of [tip, block, shroud]) {
        part.geometry.dispose();
        part.material.dispose();
      }
    };
  }, [path, playback, sceneRef]);
}
