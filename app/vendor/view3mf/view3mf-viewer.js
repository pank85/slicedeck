/*!
 * view3mf-viewer.js — vykreslení modelu na canvas, bez závislostí
 *
 * Potřebuje jen view3mf-parser.js kvůli tvaru dat. Sám o sobě neumí číst
 * soubory a nedělá žádné UI — dostane hotový model a paletu zvenku.
 *
 *   const v = new View3mf.Viewer(canvas, { upAxis:'z', bed:{ width:210, depth:250 } });
 *   v.setModel(await View3mf.parse(file));
 *   v.setPalette(['#E8532F', '#2B2B2B']);
 *
 * Licence: MIT
 */
(function (root) {
'use strict';

/* ================================================================
   Matematika
   ================================================================ */
const dot = (a,b) => a[0]*b[0] + a[1]*b[1] + a[2]*b[2];
const cross = (a,b) => [a[1]*b[2]-a[2]*b[1], a[2]*b[0]-a[0]*b[2], a[0]*b[1]-a[1]*b[0]];
const norm = v => { const l = Math.hypot(v[0],v[1],v[2]) || 1; return [v[0]/l, v[1]/l, v[2]/l]; };
const add = (a,b) => [a[0]+b[0], a[1]+b[1], a[2]+b[2]];
const sub = (a,b) => [a[0]-b[0], a[1]-b[1], a[2]-b[2]];
const scale = (a,s) => [a[0]*s, a[1]*s, a[2]*s];
const clamp = (v,a,b) => Math.min(b, Math.max(a, v));

function perspective(fovy, aspect, near, far) {
  const f = 1/Math.tan(fovy/2), nf = 1/(near-far);
  return new Float32Array([
    f/aspect,0,0,0,  0,f,0,0,
    0,0,(far+near)*nf,-1,  0,0,2*far*near*nf,0]);
}
function lookAt(eye, ctr, up) {
  const z = norm(sub(eye, ctr));
  let x = cross(up, z);
  if (Math.hypot(x[0],x[1],x[2]) < 1e-6) x = cross([0,1,0], z); // pohled přesně shora
  x = norm(x);
  const y = cross(z, x);
  return new Float32Array([
    x[0],y[0],z[0],0,  x[1],y[1],z[1],0,  x[2],y[2],z[2],0,
    -dot(x,eye), -dot(y,eye), -dot(z,eye), 1]);
}
function mul4(a,b) {
  const o = new Float32Array(16);
  for (let c = 0; c < 4; c++) for (let r = 0; r < 4; r++)
    o[c*4+r] = a[r]*b[c*4] + a[4+r]*b[c*4+1] + a[8+r]*b[c*4+2] + a[12+r]*b[c*4+3];
  return o;
}
const ident4 = () => new Float32Array([1,0,0,0, 0,1,0,0, 0,0,1,0, 0,0,0,1]);

/* kvaterniony — pro volné otáčení a plynulý návrat domů */
const qMul = (a,b) => [
  a[3]*b[0] + a[0]*b[3] + a[1]*b[2] - a[2]*b[1],
  a[3]*b[1] - a[0]*b[2] + a[1]*b[3] + a[2]*b[0],
  a[3]*b[2] + a[0]*b[1] - a[1]*b[0] + a[2]*b[3],
  a[3]*b[3] - a[0]*b[0] - a[1]*b[1] - a[2]*b[2]];
function qAxis(axis, ang) {
  const a = norm(axis), s = Math.sin(ang/2);
  return [a[0]*s, a[1]*s, a[2]*s, Math.cos(ang/2)];
}
function qNorm(q) {
  const l = Math.hypot(q[0],q[1],q[2],q[3]) || 1;
  return [q[0]/l, q[1]/l, q[2]/l, q[3]/l];
}
function qRot(q, v) {
  const [x,y,z,w] = q;
  const tx = 2*(y*v[2] - z*v[1]), ty = 2*(z*v[0] - x*v[2]), tz = 2*(x*v[1] - y*v[0]);
  return [v[0] + w*tx + y*tz - z*ty,
          v[1] + w*ty + z*tx - x*tz,
          v[2] + w*tz + x*ty - y*tx];
}
function qSlerp(a, b, t) {
  let d = a[0]*b[0] + a[1]*b[1] + a[2]*b[2] + a[3]*b[3];
  let bb = b;
  if (d < 0) { bb = [-b[0],-b[1],-b[2],-b[3]]; d = -d; }
  if (d > 0.9995) return qNorm([a[0]+(bb[0]-a[0])*t, a[1]+(bb[1]-a[1])*t,
                                a[2]+(bb[2]-a[2])*t, a[3]+(bb[3]-a[3])*t]);
  const th = Math.acos(d), s = Math.sin(th);
  const w1 = Math.sin((1-t)*th)/s, w2 = Math.sin(t*th)/s;
  return [a[0]*w1 + bb[0]*w2, a[1]*w1 + bb[1]*w2, a[2]*w1 + bb[2]*w2, a[3]*w1 + bb[3]*w2];
}
/** Kvaternion kamery odpovídající azimutu a náklonu. */
function qFromSpherical(theta, phi) {
  return qMul(qAxis([0,0,1], theta + Math.PI/2), qAxis([1,0,0], phi));
}

/* ================================================================
   Osa nahoru
   ================================================================ */
/** Matice, která zvolenou osu modelu otočí na světové +Z. */
function upAxisMatrix(up) {
  const m = ident4();
  const set = (c0,c1,c2) => {
    // sloupce výsledné rotace
    m[0]=c0[0]; m[1]=c1[0]; m[2]=c2[0];
    m[4]=c0[1]; m[5]=c1[1]; m[6]=c2[1];
    m[8]=c0[2]; m[9]=c1[2]; m[10]=c2[2];
  };
  switch (String(up).toLowerCase()) {
    case 'x':  set([0,0,1],[0,1,0],[-1,0,0]); break;
    case '-x': set([0,0,-1],[0,1,0],[1,0,0]); break;
    case 'y':  set([1,0,0],[0,0,1],[0,-1,0]); break;
    case '-y': set([1,0,0],[0,0,-1],[0,1,0]); break;
    case '-z': set([1,0,0],[0,-1,0],[0,0,-1]); break;
    default:   break; // 'z'
  }
  return m;
}
function applyMat(m, p) {
  return [m[0]*p[0] + m[4]*p[1] + m[8]*p[2]  + m[12],
          m[1]*p[0] + m[5]*p[1] + m[9]*p[2]  + m[13],
          m[2]*p[0] + m[6]*p[1] + m[10]*p[2] + m[14]];
}

/* ================================================================
   Shadery
   ================================================================ */
function modelShaders(mode) {
  const es3 = mode === 'es3';
  const deriv = mode !== 'es1n';
  const IN = es3 ? 'in' : 'attribute', OUT = es3 ? 'out' : 'varying';
  const VIN = es3 ? 'in' : 'varying', TEX = es3 ? 'texture' : 'texture2D';

  const vs = (es3 ? '#version 300 es\n' : '') +
`${IN} vec3 aPos; ${IN} float aEx;` + (deriv ? '' : ` ${IN} vec3 aNrm;`) + `
uniform mat4 uMVP; uniform mat4 uModel; uniform float uPalW;
${OUT} vec3 vP; ${OUT} float vU;` + (deriv ? '' : ` ${OUT} vec3 vN;`) + `
void main(){
  vec4 w = uModel * vec4(aPos, 1.0);
  vP = w.xyz;
  vU = (aEx + 0.5) / uPalW;` +
  (deriv ? '' : ' vN = mat3(uModel[0].xyz, uModel[1].xyz, uModel[2].xyz) * aNrm;') + `
  gl_Position = uMVP * vec4(aPos, 1.0);
}`;

  const fs = (es3 ? '#version 300 es\n' : '') +
    (!es3 && deriv ? '#extension GL_OES_standard_derivatives : require\n' : '') +
    (es3 ? 'precision highp float;\n'
         : '#ifdef GL_FRAGMENT_PRECISION_HIGH\nprecision highp float;\n#else\nprecision mediump float;\n#endif\n') +
`${VIN} vec3 vP; ${VIN} float vU;` + (deriv ? '' : ` ${VIN} vec3 vN;`) + `
uniform vec3 uEye; uniform vec3 uKey; uniform vec3 uFill;
uniform float uAmbient; uniform sampler2D uPal;
` + (es3 ? 'out vec4 fragColor;' : '') + `
void main(){
  vec3 n = ` + (deriv ? 'normalize(cross(dFdx(vP), dFdy(vP)))' : 'normalize(vN)') + `;
  vec3 v = normalize(uEye - vP);
  if(dot(n, v) < 0.0) n = -n;

  vec4 pal = ${TEX}(uPal, vec2(vU, 0.5));
  vec3 c = pal.rgb;
  float gloss = pal.a;

  float d = max(dot(n,uKey),0.0)*0.52 + max(dot(n,uFill),0.0)*0.17 + uAmbient;
  float f = pow(1.0 - max(dot(n,v),0.0), 3.0) * 0.30 * (1.0 - gloss*0.5);

  float sh = mix(6.0, 90.0, gloss);
  float sp = pow(max(dot(reflect(-uKey, n), v), 0.0), sh) * gloss * 0.9;

  vec3 col = c * min(d, 1.06) + f + sp;
  ` + (es3 ? 'fragColor' : 'gl_FragColor') + ` = vec4(col, 1.0);
}`;
  return { vs, fs };
}

function bedShaders(es3) {
  const IN = es3 ? 'in' : 'attribute', OUT = es3 ? 'out' : 'varying';
  const VIN = es3 ? 'in' : 'varying';
  const vs = (es3 ? '#version 300 es\n' : '') +
`${IN} vec3 aPos;
uniform mat4 uMVP;
${OUT} vec3 vP;
void main(){ vP = aPos; gl_Position = uMVP * vec4(aPos, 1.0); }`;
  const fs = (es3 ? '#version 300 es\n' : '') +
    (es3 ? 'precision highp float;\n' : 'precision mediump float;\n') +
`${VIN} vec3 vP;
uniform vec4 uColor;
` + (es3 ? 'out vec4 fragColor;' : '') + `
void main(){ ` + (es3 ? 'fragColor' : 'gl_FragColor') + ` = uColor; }`;
  return { vs, fs };
}

/* ================================================================
   Výchozí nastavení
   ================================================================ */
const DEFAULTS = {
  upAxis: 'z',
  sitOnBed: true,
  // Nouzové přepínače pro prohlížeče, které hotový obrázek nezobrazí.
  // Na výpočet nemají vliv, mění jen způsob, jakým se plátno předává stránce.
  antialias: true,
  forceWebGL1: false,
  preserveDrawingBuffer: false,
  background: null,           // null = průhledné, jinak '#RRGGBB'
  ambient: 0.44,
  material: { gloss: 0.18 },  // výchozí pro všechny barvy
  controls: {
    mode: 'orbit',            // 'orbit' | 'turntable' | 'free'
    enabled: true,
    zoom: true,
    theta: -0.9,              // výchozí azimut v radiánech
    phi: 1.15,                // výchozí náklon
    minPhi: 0.02, maxPhi: Math.PI - 0.02,
    distance: 1.45,           // násobek úhlopříčky modelu
  },
  autoRotate: {
    enabled: false,
    speed: 12,                // stupňů za sekundu
    direction: 1,             // 1 nebo -1
    resume: 'continue',       // 'continue' | 'home' | 'off'
    delay: 1500,              // ms nečinnosti, než se zase rozjede
  },
  bed: {
    enabled: false,
    shape: 'rect',            // 'rect' | 'circle'
    width: 210, depth: 250,   // mm; u kruhu se bere width jako průměr
    grid: 10,                 // mm; 0 = bez mřížky
    color: '#C9CCC7', opacity: 0.55,
    lineColor: '#8E938C', lineOpacity: 0.6,
  },
};

function deepMerge(base, over) {
  const out = Array.isArray(base) ? base.slice() : Object.assign({}, base);
  for (const k in over) {
    const v = over[k];
    if (v && typeof v === 'object' && !Array.isArray(v) && typeof out[k] === 'object' && out[k])
      out[k] = deepMerge(out[k], v);
    else if (v !== undefined) out[k] = v;
  }
  return out;
}

function hexToRGB(hex) {
  const v = parseInt(String(hex).replace('#',''), 16) || 0;
  return [(v>>16)&255, (v>>8)&255, v&255];
}

/* ================================================================
   Viewer
   ================================================================ */
class Viewer {
  constructor(canvas, options) {
    if (typeof canvas === 'string') canvas = document.querySelector(canvas);
    if (!canvas) throw new Error('Viewer: chybí canvas.');
    this.canvas = canvas;
    this.opt = deepMerge(DEFAULTS, options || {});

    const glOpts = { antialias: this.opt.antialias !== false, alpha: true,
                     premultipliedAlpha: true, depth: true, stencil: false,
                     preserveDrawingBuffer: !!this.opt.preserveDrawingBuffer };
    this.isGL2 = !this.opt.forceWebGL1;
    let gl = this.isGL2 ? canvas.getContext('webgl2', glOpts) : null;
    if (!gl) { this.isGL2 = false; gl = canvas.getContext('webgl', glOpts); }
    if (!gl) throw new Error('Viewer: prohlížeč nepodporuje WebGL.');
    this.gl = gl;

    this.model = null;
    this.palette = [];
    this.gloss = [];
    this.mesh = null;
    this.needsRender = true;
    this.disposed = false;

    // stav kamery
    const c = this.opt.controls;
    this.theta = c.theta; this.phi = c.phi;
    this.q = qFromSpherical(c.theta, c.phi);
    this.radius = 100; this.base = 100;
    this.target = [0,0,0];
    this.modelMat = ident4();

    this.anim = null;          // probíhající návrat domů
    this.lastInteract = 0;
    this.dragging = null;
    this.pinch = 0;

    canvas.addEventListener('webglcontextlost', e => {
      e.preventDefault();
      console.error('View3mf: WebGL kontext ztracen.');
    });

    this._initGL();
    this._initBed();
    this._bindEvents();
    this._loop = this._loop.bind(this);
    this._raf = requestAnimationFrame(this._loop);
  }

  /* ---------------- inicializace ---------------- */

  _compile(type, src) {
    const gl = this.gl, s = gl.createShader(type);
    gl.shaderSource(s, src); gl.compileShader(s);
    if (!gl.getShaderParameter(s, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(s));
    return s;
  }
  _program(src) {
    const gl = this.gl, p = gl.createProgram();
    gl.attachShader(p, this._compile(gl.VERTEX_SHADER, src.vs));
    gl.attachShader(p, this._compile(gl.FRAGMENT_SHADER, src.fs));
    gl.linkProgram(p);
    if (!gl.getProgramParameter(p, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(p));
    return p;
  }

  _initGL() {
    const gl = this.gl;
    if (!this.isGL2) gl.getExtension('OES_standard_derivatives');

    const order = this.isGL2 ? ['es3','es1d','es1n'] : ['es1d','es1n'];
    let mode = null, err = null;
    for (const m of order) {
      try { this.prog = this._program(modelShaders(m)); mode = m; break; }
      catch (e) { err = e; }
    }
    if (!mode) throw err;
    this.useDeriv = mode !== 'es1n';
    this.shaderMode = mode;

    const P = this.prog;
    this.loc = {
      aPos: gl.getAttribLocation(P,'aPos'),
      aEx:  gl.getAttribLocation(P,'aEx'),
      aNrm: this.useDeriv ? -1 : gl.getAttribLocation(P,'aNrm'),
      uMVP: gl.getUniformLocation(P,'uMVP'),
      uModel: gl.getUniformLocation(P,'uModel'),
      uEye: gl.getUniformLocation(P,'uEye'),
      uKey: gl.getUniformLocation(P,'uKey'),
      uFill: gl.getUniformLocation(P,'uFill'),
      uAmbient: gl.getUniformLocation(P,'uAmbient'),
      uPal: gl.getUniformLocation(P,'uPal'),
      uPalW: gl.getUniformLocation(P,'uPalW'),
    };

    this.bedProg = this._program(bedShaders(this.isGL2));
    this.bedLoc = {
      aPos: gl.getAttribLocation(this.bedProg,'aPos'),
      uMVP: gl.getUniformLocation(this.bedProg,'uMVP'),
      uColor: gl.getUniformLocation(this.bedProg,'uColor'),
    };

    this.buf = { pos: gl.createBuffer(), ex: gl.createBuffer(),
                 bedFill: gl.createBuffer(), bedGrid: gl.createBuffer() };
    if (!this.useDeriv) this.buf.nrm = gl.createBuffer();

    this.palTex = gl.createTexture();
    gl.bindTexture(gl.TEXTURE_2D, this.palTex);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.NEAREST);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.NEAREST);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);

    gl.enable(gl.DEPTH_TEST);
    this._setClear();
  }

  _setClear() {
    const bg = this.opt.background;
    if (bg) { const [r,g,b] = hexToRGB(bg); this.gl.clearColor(r/255, g/255, b/255, 1); }
    else this.gl.clearColor(0, 0, 0, 0);
  }

  /* ---------------- podložka ---------------- */

  _initBed() {
    const gl = this.gl, b = this.opt.bed;
    const fill = [], grid = [];
    const z = 0;

    if (b.shape === 'circle') {
      const r = b.width / 2, N = 96;
      for (let i = 0; i < N; i++) {
        const a0 = i/N*Math.PI*2, a1 = (i+1)/N*Math.PI*2;
        fill.push(0,0,z, Math.cos(a0)*r, Math.sin(a0)*r, z, Math.cos(a1)*r, Math.sin(a1)*r, z);
      }
      if (b.grid > 0) {
        for (let x = -Math.floor(r/b.grid)*b.grid; x <= r; x += b.grid) {
          const h = Math.sqrt(Math.max(0, r*r - x*x));
          grid.push(x,-h,z, x,h,z, -h,x,z, h,x,z);
        }
      }
    } else {
      const w = b.width/2, d = b.depth/2;
      fill.push(-w,-d,z, w,-d,z, w,d,z,  -w,-d,z, w,d,z, -w,d,z);
      if (b.grid > 0) {
        for (let x = -Math.floor(w/b.grid)*b.grid; x <= w; x += b.grid) grid.push(x,-d,z, x,d,z);
        for (let y = -Math.floor(d/b.grid)*b.grid; y <= d; y += b.grid) grid.push(-w,y,z, w,y,z);
      }
    }

    this.bedFillCount = fill.length/3;
    this.bedGridCount = grid.length/3;
    gl.bindBuffer(gl.ARRAY_BUFFER, this.buf.bedFill);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(fill), gl.STATIC_DRAW);
    gl.bindBuffer(gl.ARRAY_BUFFER, this.buf.bedGrid);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(grid), gl.STATIC_DRAW);
    this.needsRender = true;
  }

  /* ---------------- model ---------------- */

  setModel(model) {
    const gl = this.gl;
    this.model = model;
    const P = model.positions;
    const n = P.length / 9;

    gl.bindBuffer(gl.ARRAY_BUFFER, this.buf.pos);
    gl.bufferData(gl.ARRAY_BUFFER, P, gl.STATIC_DRAW);

    if (!this.useDeriv) {
      const N = new Float32Array(P.length);
      for (let f = 0; f < n; f++) {
        const o = f*9;
        const ux = P[o+3]-P[o], uy = P[o+4]-P[o+1], uz = P[o+5]-P[o+2];
        const vx = P[o+6]-P[o], vy = P[o+7]-P[o+1], vz = P[o+8]-P[o+2];
        const nn = norm([uy*vz-uz*vy, uz*vx-ux*vz, ux*vy-uy*vx]);
        for (let k = 0; k < 3; k++) { N[o+k*3] = nn[0]; N[o+k*3+1] = nn[1]; N[o+k*3+2] = nn[2]; }
      }
      gl.bindBuffer(gl.ARRAY_BUFFER, this.buf.nrm);
      gl.bufferData(gl.ARRAY_BUFFER, N, gl.STATIC_DRAW);
    }

    // Float32 místo Uint16: převod celého čísla na float v atributu je sice
    // podle specifikace v pořádku, ale mezi prohlížeči je hůř prošlapaný.
    const E = new Float32Array(n*3);
    for (let f = 0; f < n; f++) {
      const e = Math.max(0, (model.faceExtruder[f] || 1) - 1);
      E[f*3] = e; E[f*3+1] = e; E[f*3+2] = e;
    }
    gl.bindBuffer(gl.ARRAY_BUFFER, this.buf.ex);
    gl.bufferData(gl.ARRAY_BUFFER, E, gl.STATIC_DRAW);

    this.mesh = { count: n*3 };
    this._placeModel();
    this.setPalette(model.palette);
    this.resetView();
    return this;
  }

  /** Spočítá matici modelu: osa nahoru, vystředění, posazení na podložku. */
  _placeModel() {
    if (!this.model) return;
    const R = upAxisMatrix(this.opt.upAxis);
    const bb = this.model.bbox;

    // obálka po otočení
    let mn = [Infinity,Infinity,Infinity], mx = [-Infinity,-Infinity,-Infinity];
    for (let i = 0; i < 8; i++) {
      const p = applyMat(R, [
        i & 1 ? bb.max[0] : bb.min[0],
        i & 2 ? bb.max[1] : bb.min[1],
        i & 4 ? bb.max[2] : bb.min[2]]);
      for (let k = 0; k < 3; k++) { mn[k] = Math.min(mn[k], p[k]); mx[k] = Math.max(mx[k], p[k]); }
    }
    const size = [mx[0]-mn[0], mx[1]-mn[1], mx[2]-mn[2]];
    const onBed = this.opt.bed.enabled && this.opt.sitOnBed;
    const t = [
      -(mn[0]+mx[0])/2,
      -(mn[1]+mx[1])/2,
      onBed ? -mn[2] : -(mn[2]+mx[2])/2,
    ];

    const M = R.slice ? new Float32Array(R) : R;
    M[12] = t[0]; M[13] = t[1]; M[14] = t[2];
    this.modelMat = M;
    this.orientedSize = size;
    this.target = [0, 0, onBed ? size[2]/2 : 0];
    this.base = (Math.hypot(size[0], size[1], size[2]) || 1) * this.opt.controls.distance;
    this.needsRender = true;
  }

  /** Vejde se model na nastavenou podložku? */
  fitsOnBed() {
    if (!this.orientedSize) return null;
    const b = this.opt.bed, s = this.orientedSize;
    if (b.shape === 'circle') return Math.hypot(s[0], s[1]) <= b.width;
    return s[0] <= b.width && s[1] <= b.depth;
  }

  /* ---------------- barvy a materiál ---------------- */

  setPalette(palette) {
    this.palette = (palette || []).slice();
    if (!this.gloss.length || this.gloss.length !== this.palette.length)
      this.gloss = this.palette.map(() => this.opt.material.gloss);
    this._uploadPalette();
    return this;
  }
  setColor(index, hex) {
    if (index < 0 || index >= this.palette.length) return this;
    this.palette[index] = hex;
    this._uploadPalette();
    return this;
  }
  /** @param {number|null} index — null nastaví všem */
  setMaterial(index, props) {
    const g = props && props.gloss;
    if (g === undefined) return this;
    if (index === null || index === undefined) this.gloss = this.palette.map(() => g);
    else if (index >= 0 && index < this.gloss.length) this.gloss[index] = g;
    this._uploadPalette();
    return this;
  }

  _uploadPalette() {
    const gl = this.gl;
    const w = Math.max(1, this.palette.length);
    const px = new Uint8Array(w*4);
    for (let i = 0; i < w; i++) {
      const [r,g,b] = hexToRGB(this.palette[i] || '#CCCCCC');
      px[i*4] = r; px[i*4+1] = g; px[i*4+2] = b;
      px[i*4+3] = Math.round(clamp(this.gloss[i] ?? this.opt.material.gloss, 0, 1) * 255);
    }
    gl.bindTexture(gl.TEXTURE_2D, this.palTex);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA, w, 1, 0, gl.RGBA, gl.UNSIGNED_BYTE, px);
    gl.useProgram(this.prog);
    gl.uniform1f(this.loc.uPalW, w);
    this.needsRender = true;
  }

  /* ---------------- nastavení za běhu ---------------- */

  setOptions(patch) {
    const before = this.opt;
    this.opt = deepMerge(this.opt, patch || {});
    if (patch && patch.background !== undefined) this._setClear();
    if (patch && patch.bed) this._initBed();
    if (patch && (patch.upAxis !== undefined || patch.bed || patch.sitOnBed !== undefined))
      this._placeModel();
    if (patch && patch.material && patch.material.gloss !== undefined
        && (!before.material || before.material.gloss !== patch.material.gloss))
      this.setMaterial(null, { gloss: patch.material.gloss });
    if (patch && patch.controls && patch.controls.mode) this._syncCamera();
    this.needsRender = true;
    return this;
  }

  /** Sladí kvaternion a sférické úhly při přepnutí režimu. */
  _syncCamera() {
    if (this.opt.controls.mode === 'free') this.q = qFromSpherical(this.theta, this.phi);
  }

  /* ---------------- kamera ---------------- */

  resetView(animate) {
    const c = this.opt.controls;
    if (animate) {
      this.anim = { t: 0, fromQ: this._cameraQ(), fromTheta: this.theta, fromPhi: this.phi,
                    toQ: qFromSpherical(c.theta, c.phi), toTheta: c.theta, toPhi: c.phi };
    } else {
      this.theta = c.theta; this.phi = c.phi;
      this.q = qFromSpherical(c.theta, c.phi);
      this.anim = null;
    }
    this.radius = this.base;
    this.needsRender = true;
    return this;
  }
  home() { return this.resetView(true); }

  _cameraQ() {
    return this.opt.controls.mode === 'free' ? this.q : qFromSpherical(this.theta, this.phi);
  }
  _eyeUp() {
    if (this.opt.controls.mode === 'free') {
      return { eye: add(this.target, qRot(this.q, [0,0,this.radius])), up: qRot(this.q, [0,1,0]) };
    }
    const sp = Math.sin(this.phi), cp = Math.cos(this.phi);
    return { eye: add(this.target, [this.radius*sp*Math.cos(this.theta),
                                    this.radius*sp*Math.sin(this.theta),
                                    this.radius*cp]),
             up: [0,0,1] };
  }

  /* ---------------- ovládání ---------------- */

  _bindEvents() {
    const cv = this.canvas;
    this._onDown = e => {
      if (!this.opt.controls.enabled) return;
      this.dragging = { x: e.clientX, y: e.clientY };
      this.lastInteract = performance.now();
      this.anim = null;
      try { cv.setPointerCapture(e.pointerId); } catch (_) {}
    };
    this._onUp = () => { this.dragging = null; this.lastInteract = performance.now(); };
    this._onMove = e => {
      if (!this.dragging) return;
      const dx = (e.clientX - this.dragging.x), dy = (e.clientY - this.dragging.y);
      this.dragging = { x: e.clientX, y: e.clientY };
      this.lastInteract = performance.now();
      const m = this.opt.controls.mode;

      if (m === 'free') {
        const qd = qMul(qAxis([0,1,0], -dx*0.0075), qAxis([1,0,0], -dy*0.0075));
        this.q = qNorm(qMul(this.q, qd));
      } else {
        this.theta -= dx * 0.0075;
        if (m !== 'turntable')
          this.phi = clamp(this.phi - dy*0.0075, this.opt.controls.minPhi, this.opt.controls.maxPhi);
      }
      this.needsRender = true;
    };
    this._onWheel = e => {
      if (!this.opt.controls.zoom) return;
      e.preventDefault();
      this.radius = clamp(this.radius * Math.exp(e.deltaY * 0.0012), this.base*0.12, this.base*8);
      this.lastInteract = performance.now();
      this.needsRender = true;
    };
    this._onTouch = e => {
      if (e.touches.length !== 2 || !this.opt.controls.zoom) return;
      e.preventDefault();
      const d = Math.hypot(e.touches[0].clientX - e.touches[1].clientX,
                           e.touches[0].clientY - e.touches[1].clientY);
      if (this.pinch) {
        this.radius = clamp(this.radius * (this.pinch/d), this.base*0.12, this.base*8);
        this.needsRender = true;
      }
      this.pinch = d;
      this.lastInteract = performance.now();
    };
    this._onTouchEnd = () => { this.pinch = 0; };

    cv.addEventListener('pointerdown', this._onDown);
    cv.addEventListener('pointerup', this._onUp);
    cv.addEventListener('pointercancel', this._onUp);
    cv.addEventListener('pointermove', this._onMove, { passive: true });
    cv.addEventListener('wheel', this._onWheel, { passive: false });
    cv.addEventListener('touchmove', this._onTouch, { passive: false });
    cv.addEventListener('touchend', this._onTouchEnd);

    if (typeof ResizeObserver !== 'undefined') {
      this._ro = new ResizeObserver(() => { this.needsRender = true; });
      this._ro.observe(cv);
    }
  }

  /* ---------------- smyčka ---------------- */

  _loop(now) {
    if (this.disposed) return;
    const dt = this._last ? Math.min(0.1, (now - this._last)/1000) : 0;
    this._last = now;

    // plynulý návrat domů
    if (this.anim) {
      this.anim.t = Math.min(1, this.anim.t + dt*1.6);
      const e = this.anim.t < 0.5 ? 2*this.anim.t*this.anim.t
                                  : 1 - Math.pow(-2*this.anim.t + 2, 2)/2;
      if (this.opt.controls.mode === 'free') this.q = qSlerp(this.anim.fromQ, this.anim.toQ, e);
      else {
        this.theta = this.anim.fromTheta + (this.anim.toTheta - this.anim.fromTheta)*e;
        this.phi   = this.anim.fromPhi   + (this.anim.toPhi   - this.anim.fromPhi)*e;
      }
      if (this.anim.t >= 1) this.anim = null;
      this.needsRender = true;
    }

    // autorotace
    const ar = this.opt.autoRotate;
    if (ar.enabled && !this.dragging && !this.anim) {
      const idle = now - this.lastInteract;
      const ready = this.lastInteract === 0 || idle > ar.delay;
      if (ready && ar.resume !== 'off') {
        if (ar.resume === 'home' && this.lastInteract !== 0 && !this._homed) {
          this._homed = true;
          this.home();
        } else {
          const d = (ar.speed * Math.PI/180) * ar.direction * dt;
          if (this.opt.controls.mode === 'free') this.q = qNorm(qMul(qAxis([0,0,1], -d), this.q));
          else this.theta += d;
          this.needsRender = true;
        }
      }
    }
    if (this.dragging) this._homed = false;

    if (this.needsRender) { this.render(); this.needsRender = false; }
    this._raf = requestAnimationFrame(this._loop);
  }

  _resize() {
    const cv = this.canvas, gl = this.gl;
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    const w = Math.max(1, Math.round(cv.clientWidth * dpr));
    const h = Math.max(1, Math.round(cv.clientHeight * dpr));
    if (cv.width !== w || cv.height !== h) { cv.width = w; cv.height = h; }
    gl.viewport(0, 0, cv.width, cv.height);
  }

  render() {
    if (this.disposed) return;
    const gl = this.gl;
    this._resize();
    gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);
    if (!this.mesh) return;

    const { eye, up } = this._eyeUp();
    const view = lookAt(eye, this.target, up);
    const proj = perspective(0.72, this.canvas.width/this.canvas.height,
                             this.base*0.02, this.base*14);
    const vp = mul4(proj, view);

    /* --- model --- */
    gl.useProgram(this.prog);
    gl.uniformMatrix4fv(this.loc.uMVP, false, mul4(vp, this.modelMat));
    gl.uniformMatrix4fv(this.loc.uModel, false, this.modelMat);
    gl.uniform3fv(this.loc.uEye, eye);
    gl.uniform1f(this.loc.uAmbient, this.opt.ambient);

    const vd = norm(sub(eye, this.target));
    let right = cross([0,0,1], vd);
    if (Math.hypot(right[0],right[1],right[2]) < 1e-6) right = [1,0,0];
    right = norm(right);
    const up2 = cross(vd, right);
    gl.uniform3fv(this.loc.uKey,  norm(add(vd, add(scale(right,0.5), scale(up2,0.55)))));
    gl.uniform3fv(this.loc.uFill, norm(sub(vd, add(scale(right,0.8), scale(up2,0.3)))));

    gl.bindBuffer(gl.ARRAY_BUFFER, this.buf.pos);
    gl.enableVertexAttribArray(this.loc.aPos);
    gl.vertexAttribPointer(this.loc.aPos, 3, gl.FLOAT, false, 0, 0);
    gl.bindBuffer(gl.ARRAY_BUFFER, this.buf.ex);
    gl.enableVertexAttribArray(this.loc.aEx);
    gl.vertexAttribPointer(this.loc.aEx, 1, gl.FLOAT, false, 0, 0);
    if (!this.useDeriv && this.loc.aNrm >= 0) {
      gl.bindBuffer(gl.ARRAY_BUFFER, this.buf.nrm);
      gl.enableVertexAttribArray(this.loc.aNrm);
      gl.vertexAttribPointer(this.loc.aNrm, 3, gl.FLOAT, false, 0, 0);
    }
    gl.activeTexture(gl.TEXTURE0);
    gl.bindTexture(gl.TEXTURE_2D, this.palTex);
    gl.uniform1i(this.loc.uPal, 0);

    gl.disable(gl.BLEND);
    gl.depthMask(true);
    gl.drawArrays(gl.TRIANGLES, 0, this.mesh.count);

    /* --- podložka: až po modelu, poloprůhledná, bez zápisu do hloubky,
           takže zespodu je model přes ni vidět --- */
    if (this.opt.bed.enabled && this.bedFillCount) {
      const b = this.opt.bed;
      gl.useProgram(this.bedProg);
      gl.uniformMatrix4fv(this.bedLoc.uMVP, false, vp);
      gl.enable(gl.BLEND);
      gl.blendFuncSeparate(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA,
                           gl.ONE, gl.ONE_MINUS_SRC_ALPHA);
      gl.depthMask(false);

      const draw = (buffer, count, hex, alpha, kind) => {
        gl.bindBuffer(gl.ARRAY_BUFFER, buffer);
        gl.enableVertexAttribArray(this.bedLoc.aPos);
        gl.vertexAttribPointer(this.bedLoc.aPos, 3, gl.FLOAT, false, 0, 0);
        const [r,g,bl] = hexToRGB(hex);
        gl.uniform4f(this.bedLoc.uColor, r/255, g/255, bl/255, alpha);
        gl.drawArrays(kind, 0, count);
      };
      draw(this.buf.bedFill, this.bedFillCount, b.color, b.opacity, gl.TRIANGLES);
      if (this.bedGridCount) draw(this.buf.bedGrid, this.bedGridCount, b.lineColor, b.lineOpacity, gl.LINES);

      gl.depthMask(true);
      gl.disable(gl.BLEND);
    }
  }

  /** Co se povedlo nastavit. Pošli výstup, když se něco nekreslí. */
  diagnostics() {
    const gl = this.gl;
    let vendor = gl.getParameter(gl.VENDOR), renderer = gl.getParameter(gl.RENDERER);
    if (/generic|mozilla|webkit/i.test(String(renderer))) {
      const dbg = gl.getExtension('WEBGL_debug_renderer_info');
      if (dbg) {
        vendor = gl.getParameter(dbg.UNMASKED_VENDOR_WEBGL);
        renderer = gl.getParameter(dbg.UNMASKED_RENDERER_WEBGL);
      }
    }

    // Přečteme skutečné pixely z grafiky. Rozliší to, jestli se nekreslí,
    // nebo se kreslí a prohlížeč to jen špatně skládá se stránkou.
    this.render();
    const rgba = (x, y) => {
      const px = new Uint8Array(4);
      try { gl.readPixels(x, y, 1, 1, gl.RGBA, gl.UNSIGNED_BYTE, px); }
      catch (e) { return 'nelze přečíst'; }
      return px[0] + ',' + px[1] + ',' + px[2] + ',' + px[3];
    };

    const d = {
      webgl2: this.isGL2,
      shader: this.shaderMode,
      derivace: this.useDeriv,
      antialias: gl.getContextAttributes ? gl.getContextAttributes().antialias : '?',
      alpha: gl.getContextAttributes ? gl.getContextAttributes().alpha : '?',
      preserveDrawingBuffer: gl.getContextAttributes
        ? gl.getContextAttributes().preserveDrawingBuffer : '?',
      vendor, renderer,
      glsl: gl.getParameter(gl.SHADING_LANGUAGE_VERSION),
      canvas: this.canvas.width + '×' + this.canvas.height,
      trojuhelniku: this.mesh ? this.mesh.count/3 : 0,
      paleta: this.palette.join(' '),
      pixelRoh: rgba(2, 2),
      pixelStred: rgba(this.canvas.width >> 1, this.canvas.height >> 1),
      kontextZtracen: gl.isContextLost(),
      chybaGL: gl.getError(),
    };
    console.table(d);
    return d;
  }

  dispose() {
    this.disposed = true;
    cancelAnimationFrame(this._raf);
    const cv = this.canvas;
    cv.removeEventListener('pointerdown', this._onDown);
    cv.removeEventListener('pointerup', this._onUp);
    cv.removeEventListener('pointercancel', this._onUp);
    cv.removeEventListener('pointermove', this._onMove);
    cv.removeEventListener('wheel', this._onWheel);
    cv.removeEventListener('touchmove', this._onTouch);
    cv.removeEventListener('touchend', this._onTouchEnd);
    if (this._ro) this._ro.disconnect();
    const gl = this.gl;
    for (const k in this.buf) gl.deleteBuffer(this.buf[k]);
    gl.deleteTexture(this.palTex);
    gl.deleteProgram(this.prog);
    gl.deleteProgram(this.bedProg);
  }
}

const api = { Viewer, upAxisMatrix, DEFAULTS };
root.View3mf = Object.assign(root.View3mf || {}, api);
if (typeof module !== 'undefined' && module.exports) module.exports = api;

})(typeof globalThis !== 'undefined' ? globalThis : this);
