import * as THREE from "three";

const canvas = document.getElementById("hero-canvas");
const prefersReducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;

const ACCENT_BID = new THREE.Color(0x3ddc97);
const ACCENT_ASK = new THREE.Color(0xff5d6c);
const ACCENT_CORE = new THREE.Color(0x4f8cff);

const scene = new THREE.Scene();
scene.fog = new THREE.FogExp2(0x05070a, 0.03);

const camera = new THREE.PerspectiveCamera(
  45,
  window.innerWidth / window.innerHeight,
  0.1,
  100
);
camera.position.set(0, 2.2, 13);

const renderer = new THREE.WebGLRenderer({
  canvas,
  antialias: true,
  alpha: false,
  preserveDrawingBuffer: true,
});
renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
renderer.setClearColor(0x05070a, 1);

scene.add(new THREE.AmbientLight(0x30405a, 1.6));
const key = new THREE.PointLight(0x4f8cff, 80, 40);
key.position.set(6, 6, 6);
scene.add(key);
const rim = new THREE.PointLight(0x3ddc97, 60, 40);
rim.position.set(-6, -3, -4);
scene.add(rim);

// --- Engine core: layered wireframe icosahedra, the "deterministic matcher" ---
// Unlit (MeshBasicMaterial) so the core reads as a bright shape regardless of
// scene lighting -- this is the focal element and must never look dim.
const core = new THREE.Group();
scene.add(core);

const coreGeo = new THREE.IcosahedronGeometry(1.8, 1);
const coreMat = new THREE.MeshBasicMaterial({
  color: ACCENT_CORE,
  wireframe: true,
  transparent: true,
  opacity: 0.95,
});
const coreMesh = new THREE.Mesh(coreGeo, coreMat);
core.add(coreMesh);

const coreGlowGeo = new THREE.IcosahedronGeometry(1.84, 1);
const coreGlowMat = new THREE.MeshBasicMaterial({
  color: ACCENT_CORE,
  wireframe: true,
  transparent: true,
  opacity: 0.25,
});
core.add(new THREE.Mesh(coreGlowGeo, coreGlowMat));

const innerGeo = new THREE.IcosahedronGeometry(0.95, 0);
const innerMat = new THREE.MeshBasicMaterial({
  color: 0xffffff,
  transparent: true,
  opacity: 0.95,
});
const innerMesh = new THREE.Mesh(innerGeo, innerMat);
core.add(innerMesh);

// --- Price-level rings: orbiting particles for bids (below) and asks (above) ---
function buildLevelRing({ color, radiusStart, levels, y, spin }) {
  const group = new THREE.Group();
  group.position.y = y;
  group.userData.spin = spin;

  for (let i = 0; i < levels; i++) {
    const radius = radiusStart + i * 0.42;
    const count = 10 + i * 4;
    const ringGeo = new THREE.BufferGeometry();
    const positions = new Float32Array(count * 3);
    const baseAngles = new Float32Array(count);

    for (let p = 0; p < count; p++) {
      const angle = (p / count) * Math.PI * 2;
      baseAngles[p] = angle;
      positions[p * 3] = Math.cos(angle) * radius;
      positions[p * 3 + 1] = 0;
      positions[p * 3 + 2] = Math.sin(angle) * radius;
    }

    ringGeo.setAttribute("position", new THREE.BufferAttribute(positions, 3));

    const size = 0.16 - i * 0.01;
    const opacity = 0.95 - i * 0.1;
    const mat = new THREE.PointsMaterial({
      color,
      size: Math.max(size, 0.1),
      transparent: true,
      opacity: Math.max(opacity, 0.5),
      sizeAttenuation: true,
    });

    const points = new THREE.Points(ringGeo, mat);
    points.userData.radius = radius;
    points.userData.baseAngles = baseAngles;
    points.userData.speed = 0.08 - i * 0.012;
    group.add(points);
  }

  return group;
}

const bidRing = buildLevelRing({
  color: ACCENT_BID,
  radiusStart: 2.1,
  levels: 6,
  y: -0.9,
  spin: 0.05,
});
const askRing = buildLevelRing({
  color: ACCENT_ASK,
  radiusStart: 2.1,
  levels: 6,
  y: 0.9,
  spin: -0.04,
});
scene.add(bidRing, askRing);

// --- Matched-trade pulses: particles that fly from a ring toward the core ---
const MAX_PULSES = 24;
const pulseGeo = new THREE.SphereGeometry(0.05, 8, 8);
const pulses = [];
for (let i = 0; i < MAX_PULSES; i++) {
  const mat = new THREE.MeshBasicMaterial({
    color: Math.random() > 0.5 ? ACCENT_BID : ACCENT_ASK,
    transparent: true,
    opacity: 0,
  });
  const mesh = new THREE.Mesh(pulseGeo, mat);
  mesh.visible = false;
  scene.add(mesh);
  pulses.push({ mesh, t: 1, from: new THREE.Vector3(), active: false });
}

function spawnPulse() {
  const p = pulses.find((p) => !p.active);
  if (!p) return;
  const fromBid = Math.random() > 0.5;
  const angle = Math.random() * Math.PI * 2;
  const radius = 2.1 + Math.random() * 1.8;
  p.from.set(
    Math.cos(angle) * radius,
    fromBid ? -0.9 : 0.9,
    Math.sin(angle) * radius
  );
  p.mesh.material.color.set(fromBid ? ACCENT_BID : ACCENT_ASK);
  p.t = 0;
  p.active = true;
  p.mesh.visible = true;
}

// --- Starfield backdrop ---
const starGeo = new THREE.BufferGeometry();
const starCount = 900;
const starPos = new Float32Array(starCount * 3);
for (let i = 0; i < starCount; i++) {
  const r = 20 + Math.random() * 40;
  const theta = Math.random() * Math.PI * 2;
  const phi = Math.acos(Math.random() * 2 - 1);
  starPos[i * 3] = r * Math.sin(phi) * Math.cos(theta);
  starPos[i * 3 + 1] = r * Math.sin(phi) * Math.sin(theta);
  starPos[i * 3 + 2] = r * Math.cos(phi);
}
starGeo.setAttribute("position", new THREE.BufferAttribute(starPos, 3));
const starMat = new THREE.PointsMaterial({
  color: 0xaebbd0,
  size: 0.05,
  transparent: true,
  opacity: 0.75,
});
scene.add(new THREE.Points(starGeo, starMat));

// --- Pointer parallax ---
const pointer = { x: 0, y: 0 };
window.addEventListener("pointermove", (e) => {
  pointer.x = (e.clientX / window.innerWidth) * 2 - 1;
  pointer.y = (e.clientY / window.innerHeight) * 2 - 1;
});

// The canvas fills the hero; the book sits in the free band at its foot
// (the hero's bottom padding), so nothing is drawn behind the text.
const hero = canvas.parentElement;
const ringTilt = 0.17; // camera height per unit of distance
let distance = 13;
function layout() {
  const w = hero.clientWidth;
  const h = hero.clientHeight;
  const band = parseFloat(getComputedStyle(hero).paddingBottom);
  const pxPerUnit = band / 4.6;
  distance = h / (2 * Math.tan((camera.fov * Math.PI) / 360) * pxPerUnit);
  camera.aspect = w / h;
  scene.fog.density = 0.3 / distance;
  camera.setViewOffset(w, h, 0, h / 2 - (h - band * 0.52), w, h);
  camera.position.set(0, distance * ringTilt, distance);
  camera.lookAt(0, 0, 0);
  renderer.setSize(w, h, false);
  renderer.render(scene, camera);
}
layout();
new ResizeObserver(layout).observe(hero);

const clock = new THREE.Clock();
let nextPulseAt = 1.2;

function animateRing(ring, elapsed) {
  ring.children.forEach((points) => {
    const posAttr = points.geometry.getAttribute("position");
    const baseAngles = points.userData.baseAngles;
    const radius = points.userData.radius;
    const speed = points.userData.speed;
    for (let p = 0; p < baseAngles.length; p++) {
      const angle = baseAngles[p] + elapsed * speed * (ring.userData.spin > 0 ? 1 : -1);
      posAttr.setX(p, Math.cos(angle) * radius);
      posAttr.setZ(p, Math.sin(angle) * radius);
    }
    posAttr.needsUpdate = true;
  });
}

function tick() {
  requestAnimationFrame(tick);
  if (window.scrollY > hero.clientHeight) return; // scrolled past the scene

  const elapsed = clock.getElapsedTime();
  const delta = Math.min(clock.getDelta(), 0.05);

  core.rotation.y = elapsed * 0.18;
  core.rotation.x = Math.sin(elapsed * 0.3) * 0.15;
  innerMesh.rotation.y = -elapsed * 0.4;
  innerMesh.rotation.x = elapsed * 0.25;

  animateRing(bidRing, elapsed);
  animateRing(askRing, elapsed);

  if (elapsed > nextPulseAt) {
    spawnPulse();
    nextPulseAt = elapsed + 0.35 + Math.random() * 0.9;
  }

  pulses.forEach((p) => {
    if (!p.active) return;
    p.t += delta * 1.1;
    if (p.t >= 1) {
      p.active = false;
      p.mesh.visible = false;
      return;
    }
    p.mesh.position.lerpVectors(p.from, new THREE.Vector3(0, 0, 0), p.t);
    p.mesh.material.opacity = Math.sin(p.t * Math.PI);
  });

  camera.position.x += (pointer.x * 0.1 * distance - camera.position.x) * 0.03;
  camera.position.y += ((ringTilt - pointer.y * 0.06) * distance - camera.position.y) * 0.03;
  camera.lookAt(0, 0, 0);

  renderer.render(scene, camera);
}

if (!prefersReducedMotion) tick();
