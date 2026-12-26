import * as THREE from 'three';
import { GLTFLoader } from 'three/addons/loaders/GLTFLoader.js';
import { OrbitControls } from 'three/addons/controls/OrbitControls.js';
import { VRMLoaderPlugin, VRMUtils } from '@pixiv/three-vrm';
import { frenchVisemes } from './visemes.js?v=1';

const PHONEME_VOWELS = ['aa', 'ih', 'ou', 'ee', 'oh'];
const EMOTION_NAMES = ['happy', 'angry', 'sad', 'relaxed', 'surprised'];

const CAMERA_PRESETS = {
  portrait: { pos: [0, 1.44, 1.18], target: [0, 1.38, 0] },
  bust:     { pos: [0, 1.32, 1.85], target: [0, 1.24, 0] },
  full:     { pos: [0, 1.05, 3.15], target: [0, 0.95, 0] },
};

export class AnimeVRMStage {
  constructor(canvas, opts = {}) {
    this.canvas = canvas;
    this.onLoadStart = opts.onLoadStart || (() => {});
    this.onLoadProgress = opts.onLoadProgress || (() => {});
    this.onLoadDone = opts.onLoadDone || (() => {});
    this.onLoadError = opts.onLoadError || (() => {});

    this.vrm = null;
    this.currentModelUrl = null;
    this.isSpeaking = false;
    this.isListening = false;
    this.isThinking = false;
    this.isReadingBook = false;
    this.isMusicPlaying = false;
    this.audioLevel = 0;
    this.currentWord = '';
    this.targetEmotion = 'relaxed';
    this.emotionIntensity = 0.25;
    this.currentEmotions = { happy: 0, angry: 0, sad: 0, relaxed: 0.25, surprised: 0 };
    this.currentMouth = { aa: 0, ih: 0, ou: 0, ee: 0, oh: 0 };

    // Blink, cute reaction & tsundere scold state
    this.blinkTimer = 2.4;
    this.blinkPhase = 0; // 0 = open, >0 = blinking
    this.doubleBlinkQueued = false;
    this._reactTimer = 0;
    this._reactType = 0;
    this._reactIndex = 0;
    this._scoldTimer = 0;
    this._scoldLevel = 0;
    this._bones = null;
    this._baseRimIntensity = 0.95;

    // Camera animation
    this.camAnim = null;

    // Mouse gentle eye tracking
    this.pointerNDC = { x: 0, y: 0 };

    this._initScene();
    this._initLighting();
    this._initEnvironment();
    this._bindEvents();

    this._lastFrameMs = performance.now();
    this.elapsed = 0;
    this._raf = null;
    this._animate();
  }

  _initScene() {
    this.scene = new THREE.Scene();

    const width = Math.max(this.canvas.clientWidth || 480, 1);
    const height = Math.max(this.canvas.clientHeight || 560, 1);

    this.camera = new THREE.PerspectiveCamera(28, width / height, 0.1, 30);
    this.camera.position.set(...CAMERA_PRESETS.bust.pos);

    this.renderer = new THREE.WebGLRenderer({
      canvas: this.canvas,
      antialias: true,
      alpha: true,
      powerPreference: 'high-performance',
    });
    const isNarrowInit = window.innerWidth < 900;
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, isNarrowInit ? 1.75 : 2));
    this.renderer.setSize(width, height, false);
    this.renderer.outputColorSpace = THREE.SRGBColorSpace;
    this.renderer.toneMapping = THREE.ACESFilmicToneMapping;
    this.renderer.toneMappingExposure = 1.07;

    this.controls = new OrbitControls(this.camera, this.canvas);
    this.controls.target.set(...CAMERA_PRESETS.bust.target);
    this.controls.enableDamping = true;
    this.controls.dampingFactor = 0.065;
    this.controls.enablePan = false;
    // Disable 2-finger canvas zoom on touch phones so Safari NEVER triggers accidental pinch-zoom
    this.controls.enableZoom = window.innerWidth > 920;
    this.controls.minDistance = 0.85;
    this.controls.maxDistance = 4.2;
    this.controls.minPolarAngle = Math.PI * 0.28;
    this.controls.maxPolarAngle = Math.PI * 0.68;
    this.controls.update();

    this.lookAtTarget = new THREE.Object3D();
    this.lookAtTarget.position.set(0, 1.38, 2.2);
    this.scene.add(this.lookAtTarget);

    this.loader = new GLTFLoader();
    this.loader.register((parser) => new VRMLoaderPlugin(parser));
  }

  _initLighting() {
    // Soft warm anime studio three-point lighting
    this.hemiLight = new THREE.HemisphereLight(0xfff7f2, 0xd8c6be, 0.95);
    this.scene.add(this.hemiLight);

    this.keyLight = new THREE.DirectionalLight(0xfff5ec, 1.35);
    this.keyLight.position.set(1.4, 2.4, 2.2);
    this.scene.add(this.keyLight);

    this.fillLight = new THREE.DirectionalLight(0xfde8ef, 0.55);
    this.fillLight.position.set(-1.8, 1.5, 1.4);
    this.scene.add(this.fillLight);

    // Warm sakura rim light for crisp anime silhouette
    this.rimLight = new THREE.DirectionalLight(0xffccd9, 0.95);
    this.rimLight.position.set(-0.6, 2.1, -2.0);
    this.scene.add(this.rimLight);
  }

  _makePetalTexture(colorInner, colorOuter) {
    const c = document.createElement('canvas');
    c.width = 64;
    c.height = 64;
    const ctx = c.getContext('2d');
    ctx.translate(32, 32);
    ctx.rotate(-0.35);
    const grad = ctx.createRadialGradient(0, -4, 2, 0, 0, 26);
    grad.addColorStop(0, colorInner);
    grad.addColorStop(0.72, colorOuter);
    grad.addColorStop(1, 'rgba(255, 220, 232, 0)');
    ctx.fillStyle = grad;
    ctx.beginPath();
    ctx.moveTo(0, 22);
    ctx.bezierCurveTo(-19, 8, -17, -17, -3, -22);
    ctx.lineTo(0, -14);
    ctx.lineTo(3, -22);
    ctx.bezierCurveTo(17, -17, 19, 8, 0, 22);
    ctx.closePath();
    ctx.fill();
    return new THREE.CanvasTexture(c);
  }

  _makeSparkleTexture() {
    // Luminous Makoto Shinkai 4-point cross-flare anime bokeh star
    const c = document.createElement('canvas');
    c.width = 64;
    c.height = 64;
    const ctx = c.getContext('2d');
    const g = ctx.createRadialGradient(32, 32, 0.5, 32, 32, 31);
    g.addColorStop(0, 'rgba(255, 255, 245, 1)');
    g.addColorStop(0.22, 'rgba(255, 236, 178, 0.92)');
    g.addColorStop(0.55, 'rgba(255, 198, 214, 0.28)');
    g.addColorStop(1, 'rgba(255, 198, 214, 0)');
    ctx.fillStyle = g;
    ctx.fillRect(0, 0, 64, 64);

    // Tapered diamond star beams
    ctx.fillStyle = 'rgba(255, 255, 250, 0.96)';
    ctx.beginPath();
    ctx.moveTo(32, 4); ctx.quadraticCurveTo(33.5, 30.5, 60, 32);
    ctx.quadraticCurveTo(33.5, 33.5, 32, 60);
    ctx.quadraticCurveTo(30.5, 33.5, 4, 32);
    ctx.quadraticCurveTo(30.5, 30.5, 32, 4);
    ctx.closePath();
    ctx.fill();
    return new THREE.CanvasTexture(c);
  }

  _makeSnowTexture() {
    // Crisp crystalline 6-point anime winter snowflake
    const c = document.createElement('canvas');
    c.width = 64;
    c.height = 64;
    const ctx = c.getContext('2d');
    const g = ctx.createRadialGradient(32, 32, 1, 32, 32, 26);
    g.addColorStop(0, 'rgba(255, 255, 255, 1)');
    g.addColorStop(0.45, 'rgba(224, 242, 255, 0.75)');
    g.addColorStop(1, 'rgba(224, 242, 255, 0)');
    ctx.fillStyle = g;
    ctx.fillRect(0, 0, 64, 64);
    ctx.save();
    ctx.translate(32, 32);
    ctx.strokeStyle = 'rgba(255, 255, 255, 0.92)';
    ctx.lineWidth = 2;
    ctx.lineCap = 'round';
    for (let a = 0; a < 3; a++) {
      ctx.rotate(Math.PI / 3);
      ctx.beginPath();
      ctx.moveTo(0, -18); ctx.lineTo(0, 18);
      ctx.stroke();
    }
    ctx.restore();
    return new THREE.CanvasTexture(c);
  }

  _buildParticleCloud(count, tex, size, opacity, additive = false, zMin = -1.6, zSpan = 2.4) {
    const positions = new Float32Array(count * 3);
    const speeds = new Float32Array(count);
    const phases = new Float32Array(count);
    for (let i = 0; i < count; i++) {
      positions[i * 3] = (Math.random() - 0.5) * 3.8;
      positions[i * 3 + 1] = 0.1 + Math.random() * 2.4;
      positions[i * 3 + 2] = zMin + Math.random() * zSpan;
      speeds[i] = 0.12 + Math.random() * 0.28;
      phases[i] = Math.random() * Math.PI * 2;
    }
    const geo = new THREE.BufferGeometry();
    geo.setAttribute('position', new THREE.BufferAttribute(positions, 3));
    const mat = new THREE.PointsMaterial({
      size,
      map: tex,
      transparent: true,
      opacity,
      depthWrite: false,
      blending: additive ? THREE.AdditiveBlending : THREE.NormalBlending,
    });
    const pts = new THREE.Points(geo, mat);
    pts.userData = { speeds, phases };
    return pts;
  }

  _initEnvironment() {
    const isNarrow = window.innerWidth < 900;
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, isNarrow ? 1.35 : 2));

    this._petalTexDay = this._makePetalTexture('rgba(255, 240, 246, 0.98)', 'rgba(255, 162, 196, 0.90)');
    this._petalTexSunset = this._makePetalTexture('rgba(255, 246, 218, 0.98)', 'rgba(255, 178, 124, 0.90)');
    this._petalTexNight = this._makePetalTexture('rgba(255, 228, 244, 0.96)', 'rgba(232, 162, 212, 0.82)');

    this.effects = { petals: true, sparkles: true, snow: false };

    // Depth-layered sakura petals: background drift + close bokeh foreground parallax!
    this.petalSystem = this._buildParticleCloud(isNarrow ? 34 : 52, this._petalTexDay, 0.115, 0.92, false, -1.6, 1.9);
    this.petalFrontSystem = this._buildParticleCloud(isNarrow ? 10 : 16, this._petalTexDay, 0.185, 0.68, false, 0.45, 0.95);
    this.sparkleSystem = this._buildParticleCloud(isNarrow ? 32 : 48, this._makeSparkleTexture(), 0.118, 0.88, true, -1.4, 2.5);
    this.snowSystem = this._buildParticleCloud(isNarrow ? 38 : 60, this._makeSnowTexture(), 0.088, 0.90, false, -1.6, 2.6);
    this.snowSystem.visible = false;

    this.scene.add(this.petalSystem);
    this.scene.add(this.petalFrontSystem);
    this.scene.add(this.sparkleSystem);
    this.scene.add(this.snowSystem);

    // Subtle soft circular shadow disc under feet
    const shadowGeo = new THREE.CircleGeometry(0.55, 32);
    const shadowMat = new THREE.MeshBasicMaterial({
      color: 0x4d3430,
      transparent: true,
      opacity: 0.14,
      depthWrite: false,
    });
    this.floorShadow = new THREE.Mesh(shadowGeo, shadowMat);
    this.floorShadow.rotation.x = -Math.PI / 2;
    this.floorShadow.position.y = 0.002;
    this.scene.add(this.floorShadow);
  }

  setEffects(partial = {}) {
    Object.assign(this.effects, partial);
    if (this.petalSystem) this.petalSystem.visible = !!this.effects.petals;
    if (this.petalFrontSystem) this.petalFrontSystem.visible = !!this.effects.petals;
    if (this.sparkleSystem) this.sparkleSystem.visible = !!this.effects.sparkles;
    if (this.snowSystem) this.snowSystem.visible = !!this.effects.snow;
  }

  setSceneTheme(theme = 'day') {
    const syncPetals = (tex) => {
      if (this.petalSystem) {
        this.petalSystem.material.map = tex;
        this.petalSystem.material.needsUpdate = true;
      }
      if (this.petalFrontSystem) {
        this.petalFrontSystem.material.map = tex;
        this.petalFrontSystem.material.needsUpdate = true;
      }
    };

    if (theme === 'night') {
      this.hemiLight.color.setHex(0xd6dfff);
      this.hemiLight.groundColor.setHex(0x2d2433);
      this.hemiLight.intensity = 0.84;
      this.keyLight.color.setHex(0xffd79e);
      this.keyLight.intensity = 1.35;
      this.fillLight.color.setHex(0x9ab4ff);
      this.fillLight.intensity = 0.50;
      this.rimLight.color.setHex(0xffc987);
      this.rimLight.intensity = 1.24;
      this._baseRimIntensity = 1.24;
      syncPetals(this._petalTexNight);
      if (this.sparkleSystem) this.sparkleSystem.material.opacity = 0.94;
    } else if (theme === 'sunset') {
      this.hemiLight.color.setHex(0xffe9d6);
      this.hemiLight.groundColor.setHex(0x9c6e62);
      this.hemiLight.intensity = 0.94;
      this.keyLight.color.setHex(0xffcda0);
      this.keyLight.intensity = 1.48;
      this.fillLight.color.setHex(0xffc0cf);
      this.fillLight.intensity = 0.58;
      this.rimLight.color.setHex(0xffa67a);
      this.rimLight.intensity = 1.28;
      this._baseRimIntensity = 1.28;
      syncPetals(this._petalTexSunset);
      if (this.sparkleSystem) this.sparkleSystem.material.opacity = 0.86;
    } else {
      this.hemiLight.color.setHex(0xfff9f5);
      this.hemiLight.groundColor.setHex(0xd8c3b8);
      this.hemiLight.intensity = 1.0;
      this.keyLight.color.setHex(0xfff4e8);
      this.keyLight.intensity = 1.40;
      this.fillLight.color.setHex(0xffe5ee);
      this.fillLight.intensity = 0.60;
      this.rimLight.color.setHex(0xffc8d8);
      this.rimLight.intensity = 1.06;
      this._baseRimIntensity = 1.06;
      syncPetals(this._petalTexDay);
      if (this.sparkleSystem) this.sparkleSystem.material.opacity = 0.78;
    }
  }

  setRealTimeAtmosphere(hourFloat) {
    const h = ((hourFloat % 24) + 24) % 24;
    if (h >= 20.25 || h < 5.5) {
      this.setSceneTheme('night');
      const deepFactor = (h >= 22 || h < 4) ? 1.0 : 0.85;
      this.hemiLight.intensity = 0.78 + (1 - deepFactor) * 0.10;
      this.keyLight.intensity = 1.32;
      if (this.sparkleSystem) this.sparkleSystem.material.opacity = 0.96;
    } else if (h >= 16.75 && h < 20.25) {
      const t = (h - 16.75) / 3.5;
      this.setSceneTheme('sunset');
      this.hemiLight.color.setHex(t > 0.65 ? 0xd9a8c4 : 0xffe4cc);
      this.hemiLight.intensity = 0.96 - t * 0.18;
      this.keyLight.color.setHex(t > 0.6 ? 0xffa675 : 0xffcfa0);
      this.keyLight.intensity = 1.50 - t * 0.18;
      this.rimLight.color.setHex(t > 0.6 ? 0xff7b78 : 0xffad7a);
      this.rimLight.intensity = 1.24 + t * 0.16;
      this._baseRimIntensity = this.rimLight.intensity;
      if (this.sparkleSystem) this.sparkleSystem.material.opacity = 0.80 + t * 0.18;
    } else if (h >= 5.5 && h < 8.5) {
      this.setSceneTheme('day');
      this.hemiLight.color.setHex(0xfff0f5);
      this.hemiLight.intensity = 0.92;
      this.keyLight.color.setHex(0xffdfd2);
      this.keyLight.intensity = 1.28;
      this.rimLight.color.setHex(0xffb5cc);
      this.rimLight.intensity = 1.20;
      this._baseRimIntensity = 1.20;
    } else if (h >= 12.5 && h < 16.75) {
      this.setSceneTheme('day');
      this.hemiLight.color.setHex(0xfff8ee);
      this.hemiLight.intensity = 1.02;
      this.keyLight.color.setHex(0xffeec8);
      this.keyLight.intensity = 1.46;
      this.rimLight.color.setHex(0xffd2b8);
      this.rimLight.intensity = 1.12;
      this._baseRimIntensity = 1.12;
    } else {
      this.setSceneTheme('day');
    }
  }

  setNightMode(isNight) {
    this.setSceneTheme(isNight ? 'night' : 'day');
  }

  setMusicMode(isPlaying) {
    this.isMusicPlaying = !!isPlaying;
    if (this.isMusicPlaying && !this.isSpeaking) {
      this.setEmotion('happy', 0.42);
    } else if (!this.isSpeaking) {
      this.setEmotion('relaxed', 0.25);
    }
  }

  triggerScoldReaction(level = 0) {
    // Anime tsundere tutor reaction: "Hé ! Arrête et concentre-toi !"
    this._scoldLevel = level % 3;
    this._scoldTimer = 2.45;
    this._reactTimer = 0;
    clearTimeout(this._reactEmoTimeout);
    clearTimeout(this._scoldEmoTimeout);

    // Quick startled flash -> cute stern anime pout!
    this.setEmotion('surprised', 0.52);
    this._scoldEmoTimeout = setTimeout(() => {
      this.setEmotion('angry', 0.72);
    }, 130);

    this._reactEmoTimeout = setTimeout(() => {
      if (!this.isSpeaking) {
        this.setEmotion(this.isMusicPlaying ? 'happy' : 'relaxed', this.isMusicPlaying ? 0.42 : 0.25);
      }
    }, 2550);
  }

  triggerCuteReaction() {
    this._reactType = this._reactIndex % 3;
    this._reactIndex++;
    this._reactTimer = this._reactType === 0 ? 1.85 : 1.45;
    clearTimeout(this._reactEmoTimeout);

    if (this._reactType === 0) {
      this.setEmotion('happy', 0.82);
    } else if (this._reactType === 1) {
      this.setEmotion('happy', 0.78);
    } else {
      this.setEmotion('surprised', 0.58);
      setTimeout(() => {
        if (!this.isSpeaking) this.setEmotion('happy', 0.65);
      }, 420);
    }

    this._reactEmoTimeout = setTimeout(() => {
      if (!this.isSpeaking) {
        this.setEmotion(this.isMusicPlaying ? 'happy' : 'relaxed', this.isMusicPlaying ? 0.42 : 0.25);
      }
    }, 1850);
  }

  _bindEvents() {
    this._onResize = () => {
      const parent = this.canvas.parentElement;
      if (!parent) return;
      const w = Math.max(parent.clientWidth, 1);
      const h = Math.max(parent.clientHeight, 1);
      this.camera.aspect = w / h;
      this.camera.updateProjectionMatrix();
      this.renderer.setSize(w, h, false);
      this.controls.enableZoom = window.innerWidth > 920;
      const isPortrait = this.camera.aspect < 0.72;
      if (this.vrm && this._lastPortraitMode !== isPortrait) {
        this._lastPortraitMode = isPortrait;
        this._recalibrateCameraPresets(false);
      }
    };

    this._resizeObserver = new ResizeObserver(() => this._onResize());
    if (this.canvas.parentElement) {
      this._resizeObserver.observe(this.canvas.parentElement);
    }
    window.addEventListener('resize', this._onResize);

    this._onPointerMove = (e) => {
      const rect = this.canvas.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      const nx = ((e.clientX - rect.left) / rect.width) * 2 - 1;
      const ny = -(((e.clientY - rect.top) / rect.height) * 2 - 1);
      this.pointerNDC.x = THREE.MathUtils.clamp(nx, -1, 1);
      this.pointerNDC.y = THREE.MathUtils.clamp(ny, -1, 1);
    };
    window.addEventListener('pointermove', this._onPointerMove, { passive: true });

    this.canvas.addEventListener('webglcontextlost', (e) => {
      e.preventDefault();
    });
  }

  async loadModel(url) {
    const token = (this._loadToken = (this._loadToken || 0) + 1);
    this.onLoadStart(url);
    try {
      const gltf = await new Promise((resolve, reject) => {
        this.loader.load(
          url,
          resolve,
          (xhr) => {
            if (xhr.total > 0 && token === this._loadToken) {
              this.onLoadProgress(Math.min(100, Math.round((xhr.loaded / xhr.total) * 100)));
            }
          },
          reject
        );
      });

      const vrm = gltf.userData.vrm;
      if (token !== this._loadToken) { // another character was picked while this one was downloading
        VRMUtils.deepDispose(gltf.scene);
        return;
      }
      if (!vrm) throw new Error('Le fichier ne contient pas de modèle VRM valide.');

      // Cleanly dispose previous model
      if (this.vrm) {
        this.scene.remove(this.vrm.scene);
        VRMUtils.deepDispose(this.vrm.scene);
        this.vrm = null;
      }

      VRMUtils.removeUnnecessaryVertices(gltf.scene);
      VRMUtils.combineSkeletons(gltf.scene);

      // Ensure BOTH VRM 0.x and VRM 1.0 face the camera (+Z)
      VRMUtils.rotateVRM0(vrm);

      const aniso = Math.min(8, this.renderer.capabilities.getMaxAnisotropy());
      vrm.scene.traverse((obj) => {
        if (!obj.isMesh) return;
        obj.frustumCulled = false;
        for (const mat of [].concat(obj.material)) this._sharpenTextures(mat, aniso);
      });

      // Normalize standing height so feet touch y = 0 and head sits around y ~ 1.42
      vrm.scene.updateMatrixWorld(true);
      const box = new THREE.Box3().setFromObject(vrm.scene);
      if (Number.isFinite(box.min.y)) {
        vrm.scene.position.y -= box.min.y;
      }
      const height = box.max.y - box.min.y;
      if (height > 0.5 && height < 3.0) {
        const targetHeight = 1.56;
        const scale = targetHeight / height;
        vrm.scene.scale.setScalar(scale);
        vrm.scene.updateMatrixWorld(true);
        const box2 = new THREE.Box3().setFromObject(vrm.scene);
        vrm.scene.position.y -= box2.min.y;
      }

      if (vrm.lookAt) {
        vrm.lookAt.target = this.lookAtTarget;
      }

      this.vrm = vrm;
      this.currentModelUrl = url;
      this.scene.add(vrm.scene);

      // Cache humanoid bones once so 60/120fps _applyPose has ZERO per-frame Map lookups!
      const hm = vrm.humanoid;
      const b = (n) => hm?.getNormalizedBoneNode(n) || null;
      this._bones = {
        spine: b('spine'),
        chest: b('chest') || b('upperChest'),
        neck: b('neck'),
        head: b('head'),
        leftShoulder: b('leftShoulder'),
        rightShoulder: b('rightShoulder'),
        leftUpperArm: b('leftUpperArm'),
        rightUpperArm: b('rightUpperArm'),
        leftLowerArm: b('leftLowerArm'),
        rightLowerArm: b('rightLowerArm'),
        leftHand: b('leftHand'),
        rightHand: b('rightHand'),
      };

      // Immediately apply natural arms-down pose so she never flashes a T-pose
      this._applyPose(0, 0.016);
      this.vrm.update(0.016);

      // Recalibrate camera nicely to actual head bone height (desktop split & portrait full-screen phone!)
      const head = vrm.humanoid?.getNormalizedBoneNode('head');
      if (head) {
        const headPos = new THREE.Vector3();
        head.getWorldPosition(headPos);
        this._headY = THREE.MathUtils.clamp(headPos.y, 1.15, 1.65);
        this._lastPortraitMode = this.camera.aspect < 0.72;
        this._recalibrateCameraPresets(false);
        // Silky entrance glide-in from slightly further back
        const targetPreset = (this._lastPortraitMode && this._mobileSheetPeek) ? 'sheetPeek' : (this._activePreset || 'bust');
        const dest = CAMERA_PRESETS[targetPreset] || CAMERA_PRESETS.bust;
        this.camera.position.set(dest.pos[0], dest.pos[1] + 0.08, dest.pos[2] + 0.34);
        this.controls.update();
        this.setCameraPreset(targetPreset, true, true);
        if (this.camAnim) this.camAnim.duration = 0.92;
      }

      // Greet with a warm smile!
      this.setEmotion('happy', 0.65);
      setTimeout(() => {
        if (!this.isSpeaking) this.setEmotion('relaxed', 0.25);
      }, 2200);

      this.onLoadDone(vrm);
    } catch (err) {
      console.error('VRM load error:', err);
      if (token === this._loadToken) this.onLoadError(err);
    }
  }

  _sharpenTextures(mat, aniso) {
    // MToon exposes its maps through uniforms, standard materials as own properties.
    const values = [...Object.values(mat), ...Object.values(mat.uniforms || {}).map((u) => u?.value)];
    for (const tex of values) {
      if (!tex?.isTexture || tex.isDataTexture || tex.isCompressedTexture || tex.isRenderTargetTexture) continue;
      tex.anisotropy = aniso;
      tex.minFilter = THREE.LinearMipmapLinearFilter;
      tex.generateMipmaps = true;
      if (tex.image) tex.needsUpdate = true;
    }
  }

  // Average frame over 40 ms (a 30 fps screen is fine) for 2 s: one pixel-ratio step down, never under 1.
  _adaptQuality(rawDt) {
    if (!this.vrm || rawDt > 0.25) return; // loading hitch or tab switch
    this._perfTime = (this._perfTime || 0) + rawDt;
    this._perfFrames = (this._perfFrames || 0) + 1;
    if (this._perfTime < 2) return;
    const slow = this._perfTime / this._perfFrames > 0.04;
    this._perfTime = this._perfFrames = 0;
    const ratio = this.renderer.getPixelRatio();
    if (slow && ratio > 1) this.renderer.setPixelRatio(Math.max(1, ratio - 0.25));
  }

  _recalibrateCameraPresets(animate = false) {
    const headY = this._headY || 1.40;
    const isPortrait = this.camera.aspect < 0.72;
    if (isPortrait) {
      // Full-screen vertical phone framing: generous sky headroom + full graceful anime torso!
      CAMERA_PRESETS.portrait.pos = [0, headY - 0.02, 1.65];
      CAMERA_PRESETS.portrait.target = [0, headY - 0.14, 0];
      CAMERA_PRESETS.bust.pos = [0, headY - 0.24, 2.66];
      CAMERA_PRESETS.bust.target = [0, headY - 0.36, 0];
      CAMERA_PRESETS.full.pos = [0, headY * 0.64, 3.65];
      CAMERA_PRESETS.full.target = [0, headY * 0.56, 0];
      CAMERA_PRESETS.sheetPeek = {
        pos: [0, headY - 0.30, 2.26],
        target: [0, headY - 0.42, 0],
      };
    } else {
      CAMERA_PRESETS.portrait.pos = [0, headY + 0.04, 1.28];
      CAMERA_PRESETS.portrait.target = [0, headY - 0.04, 0];
      CAMERA_PRESETS.bust.pos = [0, headY - 0.04, 2.08];
      CAMERA_PRESETS.bust.target = [0, headY - 0.14, 0];
      CAMERA_PRESETS.full.pos = [0, headY * 0.68, 3.25];
      CAMERA_PRESETS.full.target = [0, headY * 0.62, 0];
      CAMERA_PRESETS.sheetPeek = CAMERA_PRESETS.bust;
    }
    const targetPreset = (isPortrait && this._mobileSheetPeek) ? 'sheetPeek' : (this._activePreset || 'bust');
    this.setCameraPreset(targetPreset, animate, true);
  }

  setMobileSheetPeek(isOpen) {
    this._mobileSheetPeek = !!isOpen;
    if (!this.vrm || this.camera.aspect >= 0.72) return;
    this.setCameraPreset(this._mobileSheetPeek ? 'sheetPeek' : (this._activePreset || 'bust'), true, true);
  }

  setCameraPreset(presetName, animate = true, internal = false) {
    if (!internal && presetName !== 'sheetPeek') {
      this._activePreset = presetName;
    }
    const preset = CAMERA_PRESETS[presetName] || CAMERA_PRESETS.bust;
    if (!animate) {
      this.camera.position.set(...preset.pos);
      this.controls.target.set(...preset.target);
      this.controls.update();
      this.camAnim = null;
      return;
    }
    this.camAnim = {
      startPos: this.camera.position.clone(),
      endPos: new THREE.Vector3(...preset.pos),
      startTarget: this.controls.target.clone(),
      endTarget: new THREE.Vector3(...preset.target),
      t: 0,
      duration: 0.48,
    };
  }

  setSpeaking(speaking, isReadingBook = false) {
    if (!speaking) this._hasLevel = false;
    this.isSpeaking = speaking;
    this.isReadingBook = speaking && isReadingBook;
  }

  setListening(listening) {
    this.isListening = listening;
    if (listening) {
      this.setEmotion('surprised', 0.22);
    }
  }

  setThinking(thinking) {
    this.isThinking = thinking;
  }

  setAudioLevel(level) {
    this.audioLevel = THREE.MathUtils.clamp(level, 0, 1);
    if (this.audioLevel > 0.02) this._hasLevel = true;
  }

  setCurrentWord(word, durationSec = 0.3) {
    this.currentWord = word || '';
    this._visemes = frenchVisemes(this.currentWord);
    // Numbers or symbols have no readable letters: keep a neutral opening.
    if (!this._visemes.length && /\d/.test(this.currentWord)) {
      this._visemes = [{ shape: { aa: 0.6, ih: 0, ou: 0, ee: 0, oh: 0 }, weight: 1 }];
    }
    this._visemeTotal = this._visemes.reduce((n, x) => n + x.weight, 0);
    this._wordStartMs = performance.now();
    this._wordDurMs = (durationSec > 0 ? durationSec : 0.3) * 1000;
  }

  _currentViseme(nowMs) {
    let at = ((nowMs - this._wordStartMs) / this._wordDurMs) * this._visemeTotal;
    if (!(at < this._visemeTotal)) return null; // word over (or never set)
    for (const v of this._visemes) {
      at -= v.weight;
      if (at < 0) return v.shape;
    }
    return null;
  }

  setEmotion(emotion, intensity = 0.55) {
    if (!EMOTION_NAMES.includes(emotion)) {
      this.targetEmotion = 'relaxed';
      this.emotionIntensity = 0.2;
      return;
    }
    this.targetEmotion = emotion;
    this.emotionIntensity = THREE.MathUtils.clamp(intensity, 0, 0.85);
  }

  _applyPose(t, dt) {
    if (!this.vrm || !this._bones) return;
    const B = this._bones;
    const damp = (speed) => 1 - Math.exp(-speed * dt);

    // Subtle breathing + gentle 75 BPM Lo-Fi music groove!
    const breath = Math.sin(t * 1.85);
    const sway = Math.sin(t * 0.72);
    const grooveBeat = this.isMusicPlaying ? Math.sin(t * (Math.PI * 2 * (75 / 60))) : 0;
    const grooveSway = this.isMusicPlaying ? Math.sin(t * (Math.PI * (75 / 60))) : 0;
    const speakPulse = this.isSpeaking ? Math.sin(t * 4.2) * (0.25 + this.audioLevel * 0.75) : 0;

    // Scold reaction envelope ("Arrête et concentre-toi !")
    if (this._scoldTimer > 0) this._scoldTimer = Math.max(0, this._scoldTimer - dt);
    const isScold = this._scoldTimer > 0;
    const scoldEnv = isScold ? Math.min(1, Math.sin((this._scoldTimer / 2.45) * Math.PI) * 1.25) : 0;

    // Cute reaction envelope (smooth bell curve 0 -> 1 -> 0)
    if (this._reactTimer > 0) this._reactTimer = Math.max(0, this._reactTimer - dt);
    const reactDur = this._reactType === 0 ? 1.85 : 1.45;
    const reactEnv = (!isScold && this._reactTimer > 0) ? Math.sin((this._reactTimer / reactDur) * Math.PI) : 0;
    const isWave = !isScold && this._reactTimer > 0 && this._reactType === 0;
    const isBounce = !isScold && this._reactTimer > 0 && this._reactType === 1;
    const isShy = !isScold && this._reactTimer > 0 && this._reactType === 2;

    // Spine & chest breathing + Lo-Fi sway + stern forward lean when scolding!
    if (B.spine) {
      const targetSX = 0.02 + breath * 0.012 + (this.isReadingBook ? 0.035 : 0) + Math.abs(grooveBeat) * 0.012
        + (isScold ? 0.068 * scoldEnv : 0) - (isBounce ? reactEnv * 0.04 : 0);
      const targetSZ = sway * 0.018 + grooveSway * 0.034 + (isWave ? -reactEnv * 0.04 : 0)
        + (isScold ? Math.sin(t * 7.2) * 0.028 * scoldEnv : 0);
      const targetSY = Math.sin(t * 0.45) * 0.025 + grooveSway * 0.022 + (isScold ? -0.04 * scoldEnv : 0);
      B.spine.rotation.x = THREE.MathUtils.lerp(B.spine.rotation.x, targetSX, damp(7.5));
      B.spine.rotation.z = THREE.MathUtils.lerp(B.spine.rotation.z, targetSZ, damp(7.5));
      B.spine.rotation.y = THREE.MathUtils.lerp(B.spine.rotation.y, targetSY, damp(6.5));
    }
    if (B.chest) {
      B.chest.rotation.x = breath * 0.016 + Math.abs(grooveBeat) * 0.008 + (isScold ? 0.025 * scoldEnv : 0);
      B.chest.rotation.z = sway * 0.012 + grooveSway * 0.018;
    }

    if (B.head) {
      let targetHeadX = breath * 0.018 + grooveBeat * 0.036;
      let targetHeadY = Math.sin(t * 0.55) * 0.055 + this.pointerNDC.x * 0.09;
      let targetHeadZ = Math.sin(t * 0.68) * 0.04 + grooveSway * 0.055;

      if (isScold) {
        // Stern cute anime "Non-non ! Arrête et concentre-toi !" head shake
        const shakeDecay = Math.min(1, this._scoldTimer / 1.1);
        targetHeadX = 0.075 * scoldEnv + speakPulse * 0.035;
        targetHeadY = Math.sin(t * 14.0) * 0.17 * scoldEnv * shakeDecay;
        targetHeadZ = (this._scoldLevel === 1 ? -0.10 : 0.09) * scoldEnv;
      } else if (isWave) {
        targetHeadZ = 0.14 * reactEnv;
        targetHeadX = -0.05 * reactEnv;
      } else if (isBounce) {
        targetHeadX = Math.sin(t * 11) * 0.075 * reactEnv;
        targetHeadZ = -0.09 * reactEnv;
      } else if (isShy) {
        targetHeadZ = -0.15 * reactEnv;
        targetHeadY = 0.14 * reactEnv;
        targetHeadX = 0.06 * reactEnv;
      } else if (this.isThinking) {
        targetHeadZ = 0.14;
        targetHeadY = 0.12;
        targetHeadX = -0.06;
      } else if (this.isListening) {
        targetHeadZ = -0.08 + Math.sin(t * 2.1) * 0.025;
        targetHeadX = 0.05;
        targetHeadY = 0.03;
      } else if (this.isReadingBook) {
        targetHeadX = 0.09 + speakPulse * 0.045;
        targetHeadY = Math.sin(t * 0.85) * 0.065;
        targetHeadZ = Math.sin(t * 1.1) * 0.045;
      } else if (this.isSpeaking) {
        targetHeadX = -0.01 + speakPulse * 0.055;
        targetHeadY = Math.sin(t * 1.2) * 0.075 + this.pointerNDC.x * 0.06;
        targetHeadZ = Math.sin(t * 0.95) * 0.06;
      }

      const k = damp(isScold ? 11 : 7.5);
      B.head.rotation.x = THREE.MathUtils.lerp(B.head.rotation.x, targetHeadX, k);
      B.head.rotation.y = THREE.MathUtils.lerp(B.head.rotation.y, targetHeadY, k);
      B.head.rotation.z = THREE.MathUtils.lerp(B.head.rotation.z, targetHeadZ, k);
    }
    if (B.neck) {
      B.neck.rotation.x = THREE.MathUtils.lerp(B.neck.rotation.x, this.isReadingBook ? 0.04 : (isScold ? 0.03 * scoldEnv : 0), damp(6.5));
    }

    // Shoulders & Arms — natural cute arms-down posture for BOTH VRM 1.0 (Hana) and VRM 0.x (Shino / Yui)!
    const isVrm0 = this.vrm.meta?.metaVersion === '0';
    const armSign = isVrm0 ? -1 : 1;

    if (B.leftShoulder) B.leftShoulder.rotation.z = armSign * (-0.06 - breath * 0.012 + (isShy ? reactEnv * 0.08 : 0) + (isScold ? 0.05 * scoldEnv : 0));
    if (B.rightShoulder) B.rightShoulder.rotation.z = armSign * (0.06 + breath * 0.012 - (isShy ? reactEnv * 0.08 : 0) - (isScold ? 0.06 * scoldEnv : 0));

    const gesture = this.isSpeaking ? Math.sin(t * 2.4) * 0.08 * (0.4 + this.audioLevel) : (this.isMusicPlaying ? grooveSway * 0.045 : 0);
    const gesture2 = this.isSpeaking ? Math.cos(t * 1.9) * 0.06 * (0.4 + this.audioLevel) : (this.isMusicPlaying ? -grooveSway * 0.045 : 0);
    const waveOsc = isWave ? Math.sin(t * 9.5) * 0.24 * reactEnv : 0;
    const scoldWag = isScold ? Math.sin(t * 11.5) * 0.26 * scoldEnv : 0;

    if (B.leftUpperArm) {
      // Sassy hip-tuck on left arm when scolding!
      const targetLZ = isScold ? (-1.16 + 0.34 * scoldEnv) : (-1.16 + breath * 0.018 + gesture * 0.5);
      const targetLX = isScold ? (0.14 + 0.16 * scoldEnv) : (0.14 + (this.isSpeaking ? 0.14 + gesture : 0));
      B.leftUpperArm.rotation.z = THREE.MathUtils.lerp(B.leftUpperArm.rotation.z, armSign * targetLZ, damp(8));
      B.leftUpperArm.rotation.x = THREE.MathUtils.lerp(B.leftUpperArm.rotation.x, armSign * targetLX, damp(7));
      B.leftUpperArm.rotation.y = THREE.MathUtils.lerp(B.leftUpperArm.rotation.y, isScold ? -0.22 * scoldEnv : -0.12, damp(7));
    }
    if (B.rightUpperArm) {
      const targetRZ = isScold
        ? (1.16 - 0.72 * scoldEnv)
        : (isWave ? (1.16 - 0.78 * reactEnv) : (1.16 - breath * 0.018 - gesture2 * 0.5));
      const targetRX = isScold
        ? (0.14 + 0.44 * scoldEnv)
        : (isWave ? (0.14 + 0.34 * reactEnv) : (0.14 + (this.isSpeaking ? 0.12 - gesture2 : 0)));
      B.rightUpperArm.rotation.z = THREE.MathUtils.lerp(B.rightUpperArm.rotation.z, armSign * targetRZ, damp(9.5));
      B.rightUpperArm.rotation.x = THREE.MathUtils.lerp(B.rightUpperArm.rotation.x, armSign * targetRX, damp(9));
      B.rightUpperArm.rotation.y = THREE.MathUtils.lerp(B.rightUpperArm.rotation.y, isScold ? 0.24 * scoldEnv : (isWave ? 0.30 * reactEnv : 0.12), damp(8));
    }
    if (B.leftLowerArm) {
      const targetLLY = isScold ? (-0.72 * scoldEnv) : (this.isSpeaking ? -0.36 - Math.abs(gesture) * 1.0 : -0.22);
      B.leftLowerArm.rotation.y = THREE.MathUtils.lerp(B.leftLowerArm.rotation.y, targetLLY, damp(8));
      B.leftLowerArm.rotation.z = THREE.MathUtils.lerp(B.leftLowerArm.rotation.z, armSign * (isScold ? -0.26 * scoldEnv : -0.10), damp(8));
    }
    if (B.rightLowerArm) {
      const targetRLY = isScold
        ? (1.12 * scoldEnv + scoldWag)
        : (isWave ? (1.05 * reactEnv + waveOsc) : (this.isSpeaking ? 0.36 + Math.abs(gesture2) * 1.0 : 0.22));
      const targetRLZ = isScold
        ? armSign * (0.28 * scoldEnv + scoldWag * 0.45)
        : (isWave ? armSign * (0.35 * reactEnv + waveOsc * 0.5) : armSign * 0.10);
      B.rightLowerArm.rotation.y = THREE.MathUtils.lerp(B.rightLowerArm.rotation.y, targetRLY, damp(10.5));
      B.rightLowerArm.rotation.z = THREE.MathUtils.lerp(B.rightLowerArm.rotation.z, targetRLZ, damp(10.5));
    }
    if (B.leftHand) {
      B.leftHand.rotation.z = armSign * (-0.05 + gesture * 0.35);
    }
    if (B.rightHand) {
      B.rightHand.rotation.z = armSign * (0.05 - gesture2 * 0.35 + waveOsc * 1.2 + scoldWag * 1.35);
    }

    // Direct stern eye lock when scolding, organic living drift otherwise!
    const organicEyeX = isScold ? 0 : (Math.sin(t * 0.42) * 0.14 + Math.sin(t * 0.91) * 0.05);
    const organicEyeY = isScold ? 0.03 : Math.cos(t * 0.36) * 0.04;
    const targetX = isScold ? 0 : (this.pointerNDC.x * 0.45 + organicEyeX + (this.isThinking ? 0.65 : 0));
    const targetY = 1.38 + (isScold ? 0.03 : (this.pointerNDC.y * 0.22 + organicEyeY + (this.isReadingBook ? -0.28 : 0.02) + (this.isThinking ? 0.2 : 0)));
    this.lookAtTarget.position.x = THREE.MathUtils.lerp(this.lookAtTarget.position.x, targetX, damp(isScold ? 10 : 5));
    this.lookAtTarget.position.y = THREE.MathUtils.lerp(this.lookAtTarget.position.y, targetY, damp(isScold ? 10 : 5));
  }

  _updateExpressions(t, dt) {
    const em = this.vrm?.expressionManager;
    if (!em) return;

    // 1. Natural blinking (with occasional cute double-blink)
    this.blinkTimer -= dt;
    if (this.blinkTimer <= 0 && this.blinkPhase === 0) {
      this.blinkPhase = 0.001;
    }
    let blinkVal = 0;
    if (this.blinkPhase > 0) {
      this.blinkPhase += dt * 7.8; // ~0.25s full blink
      if (this.blinkPhase >= Math.PI) {
        this.blinkPhase = 0;
        if (!this.doubleBlinkQueued && Math.random() < 0.22) {
          this.doubleBlinkQueued = true;
          this.blinkTimer = 0.12;
        } else {
          this.doubleBlinkQueued = false;
          this.blinkTimer = 2.2 + Math.random() * 3.4;
        }
      } else {
        blinkVal = Math.sin(this.blinkPhase);
      }
    }
    const happyWeight = this.currentEmotions.happy || 0;
    const effectiveBlink = Math.max(0, blinkVal * (1 - happyWeight * 0.65));
    try { em.setValue('blink', effectiveBlink); } catch {}

    // 2. Smooth emotional blending (frame-rate independent for 60Hz & 120Hz!)
    const emoSpeed = 1 - Math.exp(-6.5 * dt);
    for (const name of EMOTION_NAMES) {
      const target = name === this.targetEmotion ? this.emotionIntensity : 0;
      this.currentEmotions[name] = THREE.MathUtils.lerp(this.currentEmotions[name] || 0, target, emoSpeed);
      try { em.setValue(name, this.currentEmotions[name]); } catch {}
    }

    // 3. Lip sync: viseme timeline of the current word, scaled by the audio level
    let shape = null;
    let openness = 0;
    if (this.isSpeaking) {
      shape = this._currentViseme(performance.now());
      if (this._hasLevel) {
        openness = this.audioLevel > 0.02 ? THREE.MathUtils.clamp(this.audioLevel * 1.35, 0.2, 0.92) : 0;
      } else {
        // Browser speech synthesis gives no audio level: fake a ripple.
        openness = 0.45 + 0.18 * Math.sin(t * 17.5 + Math.cos(t * 7.3));
      }
    }
    const lipSpeed = 1 - Math.exp(-dt / 0.02); // ~60 ms to settle
    for (const v of PHONEME_VOWELS) {
      const target = shape ? shape[v] * openness : 0;
      this.currentMouth[v] = THREE.MathUtils.lerp(this.currentMouth[v] || 0, target, lipSpeed);
      try { em.setValue(v, this.currentMouth[v]); } catch {}
    }
  }

  _updateParticles(t, dt) {
    // 1. Mid/background fluttering Sakura Petals (diagonal breeze drift)
    if (this.petalSystem && this.petalSystem.visible) {
      const pos = this.petalSystem.geometry.attributes.position;
      const { speeds, phases } = this.petalSystem.userData;
      for (let i = 0; i < pos.count; i++) {
        let y = pos.getY(i) - speeds[i] * dt * 0.46;
        let x = pos.getX(i) + (Math.sin(t * 1.15 + phases[i]) * 0.16 + 0.065) * dt;
        let z = pos.getZ(i) + Math.cos(t * 0.85 + phases[i]) * 0.05 * dt;
        if (y < 0.08 || x > 2.2) {
          y = 2.48;
          x = -1.8 + Math.random() * 3.4;
        }
        pos.setXYZ(i, x, y, z);
      }
      pos.needsUpdate = true;
    }

    // 1b. Close Foreground Bokeh Sakura Petals (cinematic depth-of-field parallax!)
    if (this.petalFrontSystem && this.petalFrontSystem.visible) {
      const pos = this.petalFrontSystem.geometry.attributes.position;
      const { speeds, phases } = this.petalFrontSystem.userData;
      for (let i = 0; i < pos.count; i++) {
        let y = pos.getY(i) - speeds[i] * dt * 0.62;
        let x = pos.getX(i) + (Math.sin(t * 1.45 + phases[i]) * 0.22 + 0.11) * dt;
        if (y < 0.05 || x > 2.1) {
          y = 2.52;
          x = -1.7 + Math.random() * 3.0;
        }
        pos.setX(i, x);
        pos.setY(i, y);
      }
      pos.needsUpdate = true;
    }

    // 2. Rising Makoto Shinkai Starlight / Bokeh Fireflies (dreamy upward float + cross-flare twinkle)
    if (this.sparkleSystem && this.sparkleSystem.visible) {
      const pos = this.sparkleSystem.geometry.attributes.position;
      const { speeds, phases } = this.sparkleSystem.userData;
      for (let i = 0; i < pos.count; i++) {
        let y = pos.getY(i) + speeds[i] * dt * 0.25;
        let x = pos.getX(i) + Math.sin(t * 0.72 + phases[i]) * 0.09 * dt;
        if (y > 2.52) {
          y = 0.10;
          x = (Math.random() - 0.5) * 3.6;
        }
        pos.setX(i, x);
        pos.setY(i, y);
      }
      pos.needsUpdate = true;
      const twinkleBoost = this.isMusicPlaying ? 0.022 : 0.016;
      this.sparkleSystem.material.size = 0.108 + Math.sin(t * 2.8) * twinkleBoost;
    }

    // 3. Crystalline Winter Snowflakes
    if (this.snowSystem && this.snowSystem.visible) {
      const pos = this.snowSystem.geometry.attributes.position;
      const { speeds, phases } = this.snowSystem.userData;
      for (let i = 0; i < pos.count; i++) {
        let y = pos.getY(i) - speeds[i] * dt * 0.52;
        let x = pos.getX(i) + Math.sin(t * 0.95 + phases[i]) * 0.10 * dt;
        if (y < 0.05) {
          y = 2.52;
          x = (Math.random() - 0.5) * 3.8;
        }
        pos.setX(i, x);
        pos.setY(i, y);
      }
      pos.needsUpdate = true;
    }
  }

  _animate() {
    this._raf = requestAnimationFrame(() => this._animate());
    const nowMs = performance.now();
    const rawDt = (nowMs - this._lastFrameMs) / 1000;
    this._lastFrameMs = nowMs;
    if (document.hidden) return;
    this._adaptQuality(rawDt);

    const dt = Math.min(Math.max(rawDt, 0.001), 0.05);
    this.elapsed += dt;

    // Camera preset smooth quintic ease-out transition
    if (this.camAnim) {
      this.camAnim.t += dt / this.camAnim.duration;
      const p = Math.min(1, this.camAnim.t);
      const ease = 1 - Math.pow(1 - p, 4);
      this.camera.position.lerpVectors(this.camAnim.startPos, this.camAnim.endPos, ease);
      this.controls.target.lerpVectors(this.camAnim.startTarget, this.camAnim.endTarget, ease);
      if (p >= 1) this.camAnim = null;
    }

    this.controls.update();

    // Dynamic living rim-light shimmer synced to voice, 75-BPM Lo-Fi groove & scold flare!
    if (this.rimLight) {
      const voiceBoost = this.isSpeaking ? this.audioLevel * 0.42 : 0;
      const lofiBoost = this.isMusicPlaying ? (0.5 + 0.5 * Math.sin(this.elapsed * Math.PI * 2 * (75 / 60))) * 0.24 : 0;
      const scoldBoost = this._scoldTimer > 1.8 ? 0.55 : 0;
      const targetRim = (this._baseRimIntensity || 1.06) + voiceBoost + lofiBoost + scoldBoost;
      this.rimLight.intensity = THREE.MathUtils.lerp(this.rimLight.intensity, targetRim, 1 - Math.exp(-8 * dt));
    }

    if (this.vrm) {
      this._applyPose(this.elapsed, dt);
      this._updateExpressions(this.elapsed, dt);
      this.vrm.update(dt);
    }

    this._updateParticles(this.elapsed, dt);
    this.renderer.render(this.scene, this.camera);
  }

  dispose() {
    if (this._raf) cancelAnimationFrame(this._raf);
    clearTimeout(this._reactEmoTimeout);
    clearTimeout(this._scoldEmoTimeout);
    window.removeEventListener('resize', this._onResize);
    window.removeEventListener('pointermove', this._onPointerMove);
    this._resizeObserver?.disconnect();
    this.controls?.dispose();
    this.renderer?.dispose();
  }
}
