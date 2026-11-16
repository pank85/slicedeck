/*!
 * view3mf-parser.js — čtení 3D modelů s barvami, bez závislostí
 *
 * Umí:
 *   3MF z PrusaSliceru včetně malování štětcem (MmPaintingVersion 1 a 2),
 *        virtuálních extruderů z full_spectrum.json a rozsahů volumes
 *   STL  binární i textové, včetně barev v atributu (Magics/SolidWorks)
 *   OBJ  s materiály z MTL, i bez nich
 *   ZIP  obsahující kterýkoliv z nich
 *
 * Použití:
 *   const model = await View3mf.parse(fileOrBuffer, { name, onStep });
 *
 * Vrací:
 *   {
 *     positions:    Float32Array,  9 čísel na trojúhelník
 *     faceExtruder: Int32Array,    index do palety, 1-based
 *     palette:      ['#RRGGBB', …]
 *     paletteMeta:  [{ label?, virtual?, mix? }, …]
 *     stats:        { format, total, rendered, extruders, … }
 *     bbox:         { min:[x,y,z], max:[x,y,z], size:[x,y,z] }
 *   }
 *
 * Licence: MIT
 */
(function (root) {
'use strict';

  /* ================================================================
     SliceDeck hardening (local fork). Every limit mirrors app/preview.py so
     the browser refuses before the server-side preflight would. Errors carry
     a stable `code` so the portal can show its own English message.
     ================================================================ */
  const LIMITS = {
    inputBytes: 32 * 1024 * 1024,
    expandedMember: 64 * 1024 * 1024,
    expandedTotal: 128 * 1024 * 1024,
    members: 4096,
    triangles: 450000,
    vertices: 1350000,
    extruders: 512,
    coordinate: 1e9,
  };

  /** 3MF model units in millimetres, same table as app/preview.py. */
  const UNIT_MM = { micron:0.001, millimeter:1, centimeter:10, inch:25.4, foot:304.8, meter:1000 };

  function fail(code, message){
    const err = new Error(message);
    err.code = code;
    return err;
  }

  async function readZip(buf){
    if(buf.byteLength > LIMITS.inputBytes)
      throw fail('VIEW3MF_INPUT_TOO_LARGE', 'The archive is larger than the 32 MB preview limit.');
    const u8 = new Uint8Array(buf);
    const dv = new DataView(buf);
    let eocd = -1;
    const stop = Math.max(0, u8.length - 65558);
    for(let i = u8.length - 22; i >= stop; i--){
      if(dv.getUint32(i, true) !== 0x06054b50) continue;
      // The comment length must account for the rest of the file, otherwise
      // a payload can fake an end-of-central-directory signature.
      if(i + 22 + dv.getUint16(i + 20, true) === u8.length){ eocd = i; break; }
    }
    if(eocd < 0) throw fail('VIEW3MF_BAD_ARCHIVE', 'This is not a readable ZIP archive.');

    if(dv.getUint16(eocd + 4, true) !== 0 || dv.getUint16(eocd + 6, true) !== 0)
      throw fail('VIEW3MF_BAD_ARCHIVE', 'Multi-disk ZIP archives are not supported.');
    const diskEntries = dv.getUint16(eocd + 8, true);
    const count       = dv.getUint16(eocd + 10, true);
    const cdSize      = dv.getUint32(eocd + 12, true);
    let ptr           = dv.getUint32(eocd + 16, true);
    if(count === 0xffff || diskEntries === 0xffff || cdSize === 0xffffffff || ptr === 0xffffffff)
      throw fail('VIEW3MF_BAD_ARCHIVE', 'ZIP64 archives are not supported.');
    if(diskEntries !== count || ptr + cdSize > eocd)
      throw fail('VIEW3MF_BAD_ARCHIVE', 'The ZIP central directory is out of bounds.');
    if(count > LIMITS.members)
      throw fail('VIEW3MF_ARCHIVE_LIMIT', 'The archive has more than ' + LIMITS.members + ' members.');

    const dec = new TextDecoder();
    const files = Object.create(null);
    const seen = new Set();
    let expanded = 0;

    for(let i = 0; i < count; i++){
      if(ptr + 46 > eocd || dv.getUint32(ptr, true) !== 0x02014b50)
        throw fail('VIEW3MF_BAD_ARCHIVE', 'The ZIP central directory is damaged.');
      const flags    = dv.getUint16(ptr + 8, true);
      const method   = dv.getUint16(ptr + 10, true);
      const compSize = dv.getUint32(ptr + 20, true);
      const declared = dv.getUint32(ptr + 24, true);
      const nameLen  = dv.getUint16(ptr + 28, true);
      const extraLen = dv.getUint16(ptr + 30, true);
      const cmtLen   = dv.getUint16(ptr + 32, true);
      const localOff = dv.getUint32(ptr + 42, true);
      if(ptr + 46 + nameLen + extraLen + cmtLen > eocd)
        throw fail('VIEW3MF_BAD_ARCHIVE', 'A ZIP member name is out of bounds.');
      const name = dec.decode(u8.subarray(ptr + 46, ptr + 46 + nameLen));
      if(!name || name.startsWith('/') || name.includes('\\') || name.split('/').includes('..'))
        throw fail('VIEW3MF_BAD_ARCHIVE', 'A ZIP member has an ambiguous name.');
      // The parser looks members up case-insensitively, so names that differ
      // only by case are ambiguous too.
      const key = name.toLowerCase();
      if(seen.has(key))
        throw fail('VIEW3MF_DUPLICATE_MEMBER', 'The archive contains duplicate member names.');
      seen.add(key);

      if(flags & 1)
        throw fail('VIEW3MF_UNSUPPORTED_COMPRESSION', 'Encrypted ZIP members are not supported.');
      if(localOff + 30 > u8.length || dv.getUint32(localOff, true) !== 0x04034b50)
        throw fail('VIEW3MF_BAD_ARCHIVE', 'A ZIP member header is missing.');
      const lFlags    = dv.getUint16(localOff + 6, true);
      const lMethod   = dv.getUint16(localOff + 8, true);
      const lNameLen  = dv.getUint16(localOff + 26, true);
      const lExtraLen = dv.getUint16(localOff + 28, true);
      if(localOff + 30 + lNameLen > u8.length)
        throw fail('VIEW3MF_BAD_ARCHIVE', 'A ZIP member name is truncated.');
      const lName = dec.decode(u8.subarray(localOff + 30, localOff + 30 + lNameLen));
      if(lName !== name || lMethod !== method || (lFlags & 1) !== (flags & 1))
        throw fail('VIEW3MF_BAD_ARCHIVE', 'ZIP central and local headers disagree.');
      const dataOff = localOff + 30 + lNameLen + lExtraLen;
      if(dataOff + compSize > u8.length)
        throw fail('VIEW3MF_BAD_ARCHIVE', 'A ZIP member is truncated.');
      if(declared > LIMITS.expandedMember || expanded + declared > LIMITS.expandedTotal)
        throw fail('VIEW3MF_ARCHIVE_LIMIT', 'The archive exceeds the expanded data limit.');

      let data;
      if(method === 0){
        data = u8.subarray(dataOff, dataOff + compSize);
      } else if(method === 8){
        if(typeof DecompressionStream === 'undefined')
          throw fail('VIEW3MF_UNSUPPORTED_COMPRESSION', 'This browser cannot inflate the archive.');
        const raw = u8.subarray(dataOff, dataOff + compSize);
        try{
          const stream = new Blob([raw]).stream().pipeThrough(new DecompressionStream('deflate-raw'));
          const reader = new Response(stream).body.getReader();
          const chunks = [];
          let size = 0;
          for(;;){
            const { done, value } = await reader.read();
            if(done) break;
            size += value.length;
            // Central-directory sizes are advisory: a member that inflates past
            // its declared size is cut off here, not after arrayBuffer().
            if(size > LIMITS.expandedMember || expanded + size > LIMITS.expandedTotal){
              try{ await reader.cancel(); }catch(_){}
              throw fail('VIEW3MF_ARCHIVE_LIMIT', 'The archive exceeds the expanded data limit.');
            }
            chunks.push(value);
          }
          data = new Uint8Array(size);
          let at = 0;
          for(const chunk of chunks){ data.set(chunk, at); at += chunk.length; }
        }catch(err){
          if(err && err.code) throw err;
          throw fail('VIEW3MF_BAD_ARCHIVE', 'A ZIP member could not be inflated.');
        }
      } else {
        throw fail('VIEW3MF_UNSUPPORTED_COMPRESSION', 'Unsupported compression method ' + method + '.');
      }

      expanded += data.byteLength;
      if(data.byteLength > LIMITS.expandedMember || expanded > LIMITS.expandedTotal)
        throw fail('VIEW3MF_ARCHIVE_LIMIT', 'The archive exceeds the expanded data limit.');
      files[name] = data;
      ptr += 46 + nameLen + extraLen + cmtLen;
    }
    return files;
  }

  /* ================================================================
     2. Dekodér slic3rpe:mmu_segmentation
     Hex je číslo (poslední znak = nejnižší nibble), bity se čtou LSB-first.
       bity 0–1  počet dělených stran (00 = neděleno)
       bity 2–3  extruder, ale 11 je escape
       escape    další 4 bity, extruder = 3 + extra
     Ověřeno na PrusaSlicer 2.9.6, MmPaintingVersion 1.
     ================================================================ */
  const MAX_DEPTH = 6;
  // Full depth-6 four-way tree: 1365 branch nibbles + 4096 four-nibble leaves.
  const MAX_PAINT_HEX = 17749;

  function bitReader(hex){
    let p = 0;
    return { read(k){
      if(p + k > hex.length * 4)
        throw fail('VIEW3MF_INVALID_GEOMETRY', 'Truncated brush-paint data.');
      let v = 0;
      for(let i = 0; i < k; i++, p++){
        const nibble = parseInt(hex[hex.length - 1 - (p >> 2)], 16);
        v |= ((nibble >> (p & 3)) & 1) << i;
      }
      return v;
    }, finish(){
      const left = hex.length * 4 - p;
      if(left > 3 || (left && this.read(left) !== 0))
        throw fail('VIEW3MF_INVALID_GEOMETRY', 'Trailing brush-paint data.');
    } };
  }

  function decodeNode(r, depth){
    const split = r.read(2);
    if(split === 0){
      let s = r.read(2);
      if(s === 3){
        // MmPaintingVersion 1: 4 bity, extruder = 3 + e  (max 16)
        // MmPaintingVersion 2: e == 14 je druhý escape, 8 dalších bitů (až 272)
        // Verze 1 hodnotu 14 nikdy nezapsala, takže pravidlo platí pro obě.
        const e = r.read(4);
        s = e === 14 ? 17 + r.read(8) : 3 + e;
      }
      return { state:s };
    }
    if(depth >= MAX_DEPTH)
      throw fail('VIEW3MF_INVALID_GEOMETRY', 'Brush-paint subdivision is too deep.');
    const specialSide = r.read(2);
    const children = [];
    for(let i=0;i<split+1;i++) children.push(decodeNode(r, depth+1));
    return { split, specialSide, children };
  }

  function decodeSegmentation(hex){
    // Check before trimming, copying or decoding any attacker-controlled text.
    if(typeof hex !== 'string' || !hex.length || hex.length > MAX_PAINT_HEX || !/^[0-9a-f]+$/i.test(hex))
      throw fail('VIEW3MF_INVALID_GEOMETRY', 'Invalid or oversized brush-paint data.');
    const reader = bitReader(hex);
    const node = decodeNode(reader, 0);
    reader.finish();
    return node;
  }

  function hasSplit(node){ return node.state === undefined; }

  function countLeaves(node){
    if(node.state !== undefined) return 1;
    return node.children.reduce((a,c) => a + countLeaves(c), 0);
  }
  function statesOf(node, set){
    set = set || new Set();
    if(node.state !== undefined) set.add(node.state);
    else node.children.forEach(c => statesOf(c, set));
    return set;
  }

  const mid = (a,b) => [(a[0]+b[0])/2, (a[1]+b[1])/2, (a[2]+b[2])/2];

  /**
   * Rozdělení trojúhelníku na potomky — přesně podle TriangleSelector::perform_split()
   * z PrusaSliceru (version_2.9.0, src/libslic3r/TriangleSelector.cpp).
   *
   * Vrcholy se nejdřív přerotují tak, aby special_side byla první:
   *   a = v[s], b = v[s+1], c = v[s+2]
   * Pozor: serialize() ukládá děti POZPÁTKU ("for compatibility with PrusaSlicer 2.3.1"),
   * takže pole níž je obrácené oproti pořadí, ve kterém je zdroják vytváří.
   */
  function children(tri, split, special){
    const s = special % 3;
    const a = tri[s], b = tri[(s+1)%3], c = tri[(s+2)%3];

    if(split === 3){
      const mab = mid(a,b), mbc = mid(b,c), mca = mid(c,a);
      return [[mab,mbc,mca], [mbc,c,mca], [mab,b,mbc], [a,mab,mca]];
    }
    if(split === 2){
      // dělí se strany s a s-1, strana mezi b a c zůstává celá
      const mab = mid(a,b), mca = mid(a,c);
      return [[b,c,mca], [mab,b,mca], [a,mab,mca]];
    }
    // split === 1 : dělí se strana s+1, tedy mezi b a c
    const mbc = mid(b,c);
    return [[mbc,c,a], [a,b,mbc]];
  }

  /** Vrátí listy stromu jako trojice bodů + stav. */
  function tessellate(node, tri, out, depth){
    if(node.state !== undefined){ out.push({ tri, state:node.state }); return; }
    if(depth > 8){ out.push({ tri, state:0 }); return; }
    const kids = children(tri, node.split, node.specialSide);
    node.children.forEach((ch, i) => {
      if(kids[i]) tessellate(ch, kids[i], out, depth + 1);
    });
  }

  /* ================================================================
     3. Parser 3MF
     ================================================================ */
  function parseIni(text){
    // PrusaSlicer píše config ve stylu G-code komentářů: "; klic = hodnota"
    const out = {};
    for(let line of text.split('\n')){
      line = line.replace(/^\s*[;#]\s?/, '');
      const i = line.indexOf(' = ');
      if(i > 0) out[line.slice(0,i).trim()] = line.slice(i+3).trim();
    }
    return out;
  }

  function buildPalette(cfg){
    const ext = (cfg.extruder_colour || '').split(';');
    const fil = (cfg.filament_colour || '').split(';');
    const n = Math.max(ext.length, fil.length);
    if(n > LIMITS.extruders)
      throw fail('VIEW3MF_INVALID_RANGE', 'The slicer config declares too many extruders.');
    const out = [];
    for(let i=0;i<n;i++){
      let c = (ext[i]||'').trim() || (fil[i]||'').trim() || '#CCCCCC';
      if(!/^#[0-9a-f]{6}$/i.test(c)) c = '#CCCCCC';
      out.push(c.toUpperCase());
    }
    return out.length ? out : ['#CCCCCC'];
  }

  /* Slic3r_PE_model.config nejde přes DOMParser: PrusaSlicer do něj píše prvky
     s prefixem slic3rpe: (<slic3rpe:text> u embossovaného textu), ale nikdy
     nedeklaruje xmlns:slic3rpe. To je podle XML normy chyba a prohlížeč soubor
     odmítne. Čte se proto ručně, stejně jako model.                        */
  function metaVal(s, key){
    for(const match of s.matchAll(/<metadata\b[^>]*>/g)){
      const tag = match[0];
      if(attrStr(tag, 0, tag.length - 1, 'key="') === key)
        return attrStr(tag, 0, tag.length - 1, 'value="');
    }
    return null;
  }

  /** A non-negative integer config value; malformed values fail instead of defaulting. */
  function configInt(raw, fallback){
    if(raw === null || raw === undefined || String(raw).trim() === '') return fallback;
    const s = String(raw).trim();
    if(!/^\d+$/.test(s))
      throw fail('VIEW3MF_INVALID_RANGE', 'The slicer model config has a malformed number.');
    const n = Number(s);
    if(!Number.isSafeInteger(n) || n > LIMITS.coordinate)
      throw fail('VIEW3MF_INVALID_RANGE', 'The slicer model config has an out-of-range number.');
    return n;
  }

  /** objectId -> [{first, last, extruder}] */
  function parseModelConfig(text){
    const out = new Map();
    const starts = [];
    let p = 0;
    while(true){ const i = text.indexOf('<object ', p); if(i < 0) break; starts.push(i); p = i + 1; }

    for(let k = 0; k < starts.length; k++){
      const block = text.slice(starts[k], k + 1 < starts.length ? starts[k+1] : text.length);
      const id = attrStr(block, 0, block.indexOf('>'), 'id="');

      // <volume> se nevnořují, takže stačí rozdělit
      const parts = block.split('<volume ');
      const objEx = configInt(metaVal(parts[0], 'extruder'), 0);

      const list = [];
      for(let i = 1; i < parts.length; i++){
        const v = parts[i];
        const head = v.indexOf('>');
        const volEx = configInt(metaVal(v, 'extruder'), 0);
        const first = configInt(attrStr(v, 0, head, 'firstid="'), 0);
        const last  = configInt(attrStr(v, 0, head, 'lastid="'), 0);
        if(first > last)
          throw fail('VIEW3MF_INVALID_RANGE', 'The slicer model config has an invalid volume range.');
        if(objEx > LIMITS.extruders || volEx > LIMITS.extruders)
          throw fail('VIEW3MF_INVALID_RANGE', 'The slicer model config declares too many extruders.');
        list.push({
          first, last,
          // 0 znamená "výchozí": spadne se na objekt a pak na první extruder
          extruder: volEx || objEx || 1,
        });
      }
      if(id) out.set(id, list);
    }
    return out;
  }

  /* --- rychlé čtení atributů bez XML parseru ---------------------------
     3dmodel.model bývá u hustých sítí i přes 100 MB. DOMParser na tom
     spadne nebo běží celé minuty, tak se text prochází přímo přes
     indexOf. Malé configy jdou pořád přes DOMParser.               */
  function attrStr(s, from, to, name){
    if(from < 0 || to < from) return null;
    const key = name.slice(0, -2);
    const tag = s.slice(from, to + 1);
    // Consume quoted values whole: neither suffixes nor text inside another
    // attribute value may masquerade as the requested attribute.
    for(const m of tag.matchAll(/(?:^|\s)([^\s=]+)\s*=\s*(?:"([^"]*)"|'([^']*)')/g))
      if(m[1] === key) return m[2] === undefined ? m[3] : m[2];
    return null;
  }
  const NUMBER_XML = /^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$/;
  function xmlNumber(v){
    return v !== null && NUMBER_XML.test(v) ? Number(v) : NaN;
  }
  function attrNum(s, from, to, name){
    const v = attrStr(s, from, to, name);
    if(/^v[123]=/.test(name)) return v !== null && /^\d+$/.test(v) ? Number(v) : NaN;
    return xmlNumber(v);
  }

  /** 3MF používá řádkovou konvenci: 12 čísel = 3×3 po řádcích, pak posun. */
  function applyTransform(t, x, y, z){
    if(!t) return [x,y,z];
    return [
      x*t[0] + y*t[3] + z*t[6] + t[9],
      x*t[1] + y*t[4] + z*t[7] + t[10],
      x*t[2] + y*t[5] + z*t[8] + t[11],
    ];
  }

  /** Pole Float32 rostoucí zdvojnásobením. */
  function growable(cap){
    return { a:new Float32Array(cap), n:0,
      room(k){ if(this.n + k <= this.a.length) return;
        let c = this.a.length; while(this.n + k > c) c *= 2;
        const b = new Float32Array(c); b.set(this.a.subarray(0, this.n)); this.a = b; },
      out(){ return this.a.subarray(0, this.n); } };
  }

  /* ================================================================
     3b. Další formáty: STL, OBJ (+MTL)
     ================================================================ */

  const DEFAULT_HEX = '#B9BCB6';

  /** Rozliší barvy pro skupiny, které vlastní barvu nemají. */
  function autoHex(i, n){
    const h = (i * (360 / Math.max(3, n)) + 25) % 360;
    const s = 0.52, l = 0.56;
    const k = x => (x + h/30) % 12;
    const a = s * Math.min(l, 1-l);
    const f = x => Math.round(255 * (l - a * Math.max(-1, Math.min(k(x)-3, Math.min(9-k(x), 1)))));
    return '#' + [f(0),f(8),f(4)].map(v => v.toString(16).padStart(2,'0')).join('').toUpperCase();
  }

  function isBinarySTL(u8){
    if(u8.length < 84) return false;
    const dv = new DataView(u8.buffer, u8.byteOffset, u8.byteLength);
    return 84 + dv.getUint32(80, true) * 50 === u8.length;
  }

  function parseSTLBinary(u8){
    const dv = new DataView(u8.buffer, u8.byteOffset, u8.byteLength);
    const n = dv.getUint32(80, true);
    if(n > LIMITS.triangles)
      throw fail('VIEW3MF_EXCESSIVE_GEOMETRY', 'The model has more than ' + LIMITS.triangles + ' triangles.');
    const positions = new Float32Array(n * 9);
    const attrs = new Uint16Array(n);
    for(let i = 0; i < n; i++){
      const o = 84 + i*50;
      for(let k = 0; k < 9; k++) positions[i*9+k] = dv.getFloat32(o + 12 + k*4, true);
      attrs[i] = dv.getUint16(o + 48, true);
    }

    // Některé programy (Magics, SolidWorks) ukládají barvu do atributu:
    // nejvyšší bit = platná, zbytek 3×5 bitů RGB.
    let coloured = 0;
    for(let i = 0; i < n; i++) if(attrs[i] & 0x8000) coloured++;

    let palette = [DEFAULT_HEX], faceExtruder = new Int32Array(n).fill(1);
    if(coloured > n * 0.5){
      const map = new Map();
      const fe = new Int32Array(n);
      for(let i = 0; i < n; i++){
        const a = attrs[i];
        let hex = DEFAULT_HEX;
        if(a & 0x8000){
          const r = Math.round(((a >> 10) & 31) * 255 / 31);
          const g = Math.round(((a >>  5) & 31) * 255 / 31);
          const bl = Math.round((a & 31) * 255 / 31);
          hex = '#' + [r,g,bl].map(v => v.toString(16).padStart(2,'0')).join('').toUpperCase();
        }
        if(!map.has(hex)) map.set(hex, map.size + 1);
        fe[i] = map.get(hex);
      }
      if(map.size <= 48){ palette = [...map.keys()]; faceExtruder = fe; }
    }

    return { positions, faceExtruder, palette,
             paletteMeta: palette.map((_,i) => ({ label: palette.length > 1 ? 'Barva ' + (i+1) : 'Model' })),
             stats:{ format:'STL', total:n, rendered:n, extruders:palette.length } };
  }

  function parseSTLAscii(text){
    const pts = [];
    const re = /vertex\s+(-?[\d.eE+-]+)\s+(-?[\d.eE+-]+)\s+(-?[\d.eE+-]+)/g;
    let m;
    while((m = re.exec(text))) pts.push(+m[1], +m[2], +m[3]);
    const n = Math.floor(pts.length / 9);
    const positions = Float32Array.from(pts.slice(0, n*9));
    return { positions, faceExtruder: new Int32Array(n).fill(1),
             palette:[DEFAULT_HEX], paletteMeta:[{ label:'Model' }],
             stats:{ format:'STL', total:n, rendered:n, extruders:1 } };
  }

  /** newmtl -> barva z Kd */
  function parseMTL(text){
    const out = new Map();
    let cur = null;
    for(const raw of text.split('\n')){
      const line = raw.trim();
      if(line.startsWith('newmtl')){ cur = line.slice(6).trim(); out.set(cur, null); }
      else if(cur && /^Kd\s/.test(line)){
        const [r,g,b] = line.slice(2).trim().split(/\s+/).map(Number);
        if([r,g,b].every(v => isFinite(v))){
          const to = v => Math.round(Math.min(1, Math.max(0, v)) * 255).toString(16).padStart(2,'0');
          out.set(cur, ('#' + to(r) + to(g) + to(b)).toUpperCase());
        }
      }
    }
    return out;
  }

  function parseOBJ(text, mtlText){
    const mtl = mtlText ? parseMTL(mtlText) : new Map();
    const V = [];
    const pos = growable(1 << 16);
    const fe = [];
    const matIdx = new Map();   // jméno -> index do palety (0-based)
    const matName = [];
    let cur = -1;

    const idx = tok => {
      const i = parseInt(tok, 10);
      return i < 0 ? V.length/3 + i : i - 1;
    };

    for(const raw of text.split('\n')){
      const line = raw.trim();
      if(line.length < 2 || line[0] === '#') continue;

      if(line[0] === 'v' && line[1] === ' '){
        const a = line.slice(2).trim().split(/\s+/);
        V.push(+a[0], +a[1], +a[2]);
      }
      else if(line[0] === 'f' && line[1] === ' '){
        const toks = line.slice(2).trim().split(/\s+/).map(t => idx(t.split('/')[0]));
        if(cur < 0){ cur = 0; matIdx.set('(bez materiálu)', 0); matName.push('(bez materiálu)'); }
        // polygon -> vějíř
        for(let k = 1; k + 1 < toks.length; k++){
          const tri = [toks[0], toks[k], toks[k+1]];
          if(tri.some(i => i < 0 || i*3+2 >= V.length)) continue;
          pos.room(9);
          for(const vi of tri){
            pos.a[pos.n++] = V[vi*3];
            pos.a[pos.n++] = V[vi*3+1];
            pos.a[pos.n++] = V[vi*3+2];
          }
          fe.push(cur + 1);
        }
      }
      else if(line.startsWith('usemtl')){
        const name = line.slice(6).trim() || '(bez materiálu)';
        if(!matIdx.has(name)){ matIdx.set(name, matName.length); matName.push(name); }
        cur = matIdx.get(name);
      }
    }

    if(!matName.length){ matName.push('Model'); }
    const palette = matName.map((nm, i) => mtl.get(nm) || (matName.length > 1 ? autoHex(i, matName.length) : DEFAULT_HEX));
    const paletteMeta = matName.map(nm => ({ label: nm, mix: mtlText ? null : 'barva odhadnuta' }));

    return { positions: pos.out().slice(), faceExtruder: Int32Array.from(fe),
             palette, paletteMeta,
             stats:{ format: mtlText ? 'OBJ + MTL' : 'OBJ', total: fe.length,
                     rendered: fe.length, extruders: palette.length } };
  }

  /* ================================================================
     3c. Rozcestník podle obsahu souboru
     ================================================================ */
  async function parseAny(arrayBuffer, fileName, onStep){
    const step = async m => { if(onStep){ onStep(m); await new Promise(r => setTimeout(r, 0)); } };
    const u8 = new Uint8Array(arrayBuffer);
    const name = (fileName || '').toLowerCase();
    const dec = new TextDecoder();

    const finish = m => ({ codeTally:new Map(), paletteMeta:m.palette.map(()=>({})), ...m });

    if(/\.(step|stp|iges|igs)$/.test(name))
      throw new Error('STEP a IGES jsou plošné popisy, ne síť trojúhelníků. Načti je do PrusaSliceru a ulož jako 3MF nebo STL.');

    // ZIP?
    if(u8[0] === 0x50 && u8[1] === 0x4B && u8[2] === 0x03 && u8[3] === 0x04){
      await step('rozbaluji archiv');
      const files = await readZip(arrayBuffer);
      const keys = Object.keys(files);

      if(keys.some(k => /3dmodel\.model$/i.test(k))) return parse3MF(files, onStep);

      const objKey = keys.find(k => /\.obj$/i.test(k));
      if(objKey){
        await step('čtu OBJ');
        const mtlKey = keys.find(k => /\.mtl$/i.test(k));
        return finish(parseOBJ(dec.decode(files[objKey]), mtlKey ? dec.decode(files[mtlKey]) : null));
      }
      const stlKey = keys.find(k => /\.stl$/i.test(k));
      if(stlKey){
        await step('čtu STL');
        const b = files[stlKey];
        return finish(isBinarySTL(b) ? parseSTLBinary(b) : parseSTLAscii(dec.decode(b)));
      }
      if(keys.some(k => /\.(step|stp)$/i.test(k)))
        throw new Error('V archivu je STEP. Ten je plošný popis, ne síť trojúhelníků — načti ho do PrusaSliceru a ulož jako 3MF nebo STL.');
      throw new Error('V archivu není 3MF, OBJ ani STL.');
    }

    if(isBinarySTL(u8)){ await step('čtu STL'); return finish(parseSTLBinary(u8)); }

    const head = dec.decode(u8.subarray(0, 2048));
    if(/^\s*solid/i.test(head) && /facet|vertex/i.test(head)){
      await step('čtu STL');
      return finish(parseSTLAscii(dec.decode(u8)));
    }
    if(/\.obj$/.test(name) || /^\s*(v|vn|vt|f|o|g|mtllib)\s/m.test(head)){
      await step('čtu OBJ');
      return finish(parseOBJ(dec.decode(u8), null));
    }
    if(/^ISO-10303/.test(head))
      throw new Error('STEP je plošný popis, ne síť trojúhelníků. Načti ho do PrusaSliceru a ulož jako 3MF nebo STL.');

    throw new Error('Neznámý formát. Umím 3MF, STL, OBJ a ZIP s OBJ+MTL.');
  }

  /** Prusa_Slicer_full_spectrum.json — fyzické i virtuální (míchané) extrudery. */
  function buildSpectrum(jsonText, fallback){
    const d = JSON.parse(jsonText);
    const byId = new Map();
    const put = (e, meta) => {
      const id = Number(e.id);
      if(!Number.isInteger(id) || id < 1 || id > LIMITS.extruders)
        throw new Error('full_spectrum.json has an invalid extruder id.');
      byId.set(id, meta);
    };
    for(const e of d.physical_extruders || []) put(e, { hex:e.color, virtual:false });
    for(const e of d.virtual_extruders || []) put(e, { hex:e.color, virtual:true,
      mix:(e.components || []).map(c => Math.round(c.ratio*100) + ' % E' + c.extruder).join(' + ') });
    if(!byId.size) return null;

    const max = Math.max(...byId.keys());
    const pal = [], meta = [];
    for(let i = 1; i <= max; i++){
      const e = byId.get(i) || {};
      let h = (e.hex || '').trim();
      if(!/^#[0-9a-f]{6}$/i.test(h)) h = fallback[i-1] || '#CCCCCC';
      pal.push(h.toUpperCase());
      meta.push({ virtual:!!e.virtual, mix:e.mix || null });
    }
    return { pal, meta };
  }

  // ponytail: root namespace bindings only; scoped declarations fail closed.
  // Keep the bounded mesh scanner, rather than building a second XML tree.
  function coreXml(text){
    const core = 'http://schemas.microsoft.com/3dmanufacturing/core/2015/02';
    const production = 'http://schemas.microsoft.com/3dmanufacturing/production/2015/06';
    const prusa = 'http://schemas.slic3r.org/3mf/2017/06';
    const names = new Set(['model', 'resources', 'object', 'mesh', 'vertices',
      'vertex', 'triangles', 'triangle', 'build', 'item', 'components', 'component', 'metadata']);
    const bindings = new Map();
    const stack = [], resourceIds = new Set();
    const parents = { model:null, resources:'model', object:'resources', mesh:'object',
      vertices:'mesh', vertex:'vertices', triangles:'mesh', triangle:'triangles',
      build:'model', item:'build', components:'object', component:'components', metadata:'model' };
    let models = 0, builds = 0, resources = 0, meshFields = new Set();
    let rootSeen = false, cursor = 0;
    const invalid = () => fail('VIEW3MF_INVALID_GEOMETRY', 'Unsupported or ambiguous 3MF XML namespaces.');
    const normalized = text.replace(/<!--[\s\S]*?-->|<!\[CDATA\[[\s\S]*?\]\]>|<\?[\s\S]*?\?>|<(?:[^"'<>]|"[^"<]*"|'[^'<]*')*>/g, (tag, offset) => {
      if(text.slice(cursor, offset).includes('<')) throw invalid();
      cursor = offset + tag.length;
      // Comments/text must never feed the tag-based geometry scanner.
      if(tag.startsWith('<!--') || tag.startsWith('<![CDATA[') || tag.startsWith('<?')) return '';
      const element = /^<(\/?)([\w.-]+(?::[\w.-]+)?)(?=[\s/>])/.exec(tag);
      if(!element || tag.startsWith('<!')) throw invalid(); // No DTD/entity expansion.
      const closing = element[1], qname = element[2];
      const attrs = [];
      const tail = tag.slice(element[0].length).replace(/\/?>$/, '');
      const attr = /([^\s=]+)\s*=\s*(?:"([^"]*)"|'([^']*)')/g;
      let end = 0, match;
      while((match = attr.exec(tail))){
        if(tail.slice(end, match.index).trim()) throw invalid();
        const value = match[2] === undefined ? match[3] : match[2];
        if(/[<>"]/.test(value) || attrs.some(a => a[0] === match[1])) throw invalid();
        attrs.push([match[1], value]);
        end = attr.lastIndex;
      }
      if(tail.slice(end).trim() || (closing && attrs.length)) throw invalid();
      const declarations = attrs.filter(([key]) => key === 'xmlns' || key.startsWith('xmlns:'));
      if(rootSeen && declarations.length) throw invalid();
      for(const [key, value] of declarations){
        if(value.includes('&') || key === 'xmlns:xml' || key === 'xmlns:xmlns') throw invalid();
        bindings.set(key === 'xmlns' ? '' : key.slice(6), value);
      }
      const parts = qname.split(':');
      const local = parts[parts.length - 1];
      const uri = bindings.get(parts.length === 2 ? parts[0] : '');
      if(!rootSeen && (closing || local !== 'model' || uri !== core)) throw invalid();
      rootSeen = true;
      if(names.has(local) && uri !== core) throw invalid();
      const name = uri === core ? local : qname;
      const parent = stack.length ? stack[stack.length - 1] : null;
      if(closing){
        if(parent !== name) throw invalid();
        stack.pop();
      } else {
        if(name in parents && parent !== parents[name]) throw invalid();
        if(name === 'model' && ++models > 1) throw invalid();
        if(name === 'build' && ++builds > 1) throw invalid();
        if(name === 'resources' && ++resources > 1) throw invalid();
        if(name === 'object') meshFields = new Set();
        if(['mesh', 'vertices', 'triangles'].includes(name)){
          if(meshFields.has(name)) throw invalid();
          meshFields.add(name);
        }
        if(['vertex', 'triangle'].includes(name) && !tag.endsWith('/>')) throw invalid();
        if(parent === 'resources'){
          const id = attrs.find(([key]) => key === 'id');
          if(!id || !/^\d+$/.test(id[1]) || !Number.isSafeInteger(+id[1]) || +id[1] < 1
             || resourceIds.has(String(+id[1]))) throw invalid();
          resourceIds.add(String(+id[1]));
        }
        if(!tag.endsWith('/>')){
          if(stack.length >= 64) throw invalid();
          stack.push(name);
        }
      }
      const canonicalAttrs = new Set();
      const attributes = attrs.map(([key, value]) => {
        if(key === 'xmlns' || key.startsWith('xmlns:')) return '';
        const pair = key.split(':'), ns = bindings.get(pair[0]);
        // Namespaced attributes are not core attributes; do not let attrStr
        // mistake e.g. extension:transform for an unqualified transform.
        if(pair.length === 2 && /^(id|objectid|transform|unit|x|y|z|v1|v2|v3)$/.test(pair[1])) throw invalid();
        if(pair.length === 2 && pair[1] === 'path' && (ns === production || pair[0] === 'p'))
          throw fail('VIEW3MF_UNSUPPORTED_EXTERNAL_PARTS', 'This 3MF references external production parts; preview is not supported.');
        if(key === 'slic3rpe:mmu_segmentation' && ns && ns !== prusa) throw invalid();
        if(pair.length === 2 && ns === prusa && pair[1] === 'mmu_segmentation') key = 'slic3rpe:mmu_segmentation';
        if((key === 'id' && parent === 'resources') || (key === 'objectid' && name === 'item')){
          if(!/^\d+$/.test(value) || !Number.isSafeInteger(+value) || +value < 1) throw invalid();
          value = String(+value);
        }
        if(canonicalAttrs.has(key)) throw invalid();
        canonicalAttrs.add(key);
        return ' ' + key + '="' + value + '"';
      }).join('');
      return '<' + closing + name + attributes + (tag.endsWith('/>') ? '/>' : '>');
    });
    if(!rootSeen || stack.length || builds !== 1 || resources !== 1 || text.slice(cursor).includes('<')) throw invalid();
    return normalized;
  }

  async function parse3MF(files, onStep){
    const step = async m => { if(onStep){ onStep(m); await new Promise(r => setTimeout(r, 0)); } };
    const dec = new TextDecoder();

    const modelKeys = Object.keys(files).filter(k => /\.model$/i.test(k));
    const modelKey = Object.keys(files).find(k => /3dmodel\.model$/i.test(k));
    if(!modelKey)
      throw fail('VIEW3MF_UNSUPPORTED_MODEL_PARTS', 'The archive has no 3D/3dmodel.model part.');

    const text = coreXml(dec.decode(files[modelKey]));
    // Components and external p:path parts are not expanded by this parser.
    // Rendering only the sibling meshes would be a plausible but wrong preview.
    if(/<components\b/i.test(text)){
      if(/\bp:path\s*=/i.test(text))
        throw fail('VIEW3MF_UNSUPPORTED_EXTERNAL_PARTS', 'This 3MF references external production parts; preview is not supported.');
      throw fail('VIEW3MF_UNSUPPORTED_COMPONENTS', 'This 3MF uses component objects; preview is not supported.');
    }
    if(modelKeys.length > 1)
      throw fail('VIEW3MF_UNSUPPORTED_MODEL_PARTS', 'The archive has extra .model parts; external production parts are not supported.');

    // hlavička: jen prvních pár kilobajtů, ne celý soubor
    const head = text.slice(0, 4096);
    const unitRaw = attrStr(text, 0, text.indexOf('>'), 'unit="');
    const unit = unitRaw === null ? 'millimeter' : unitRaw.trim().toLowerCase();
    if(!Object.hasOwn(UNIT_MM, unit))
      throw fail('VIEW3MF_UNSUPPORTED_UNIT', 'Unsupported 3MF unit: ' + unit + '.');
    const unitScale = UNIT_MM[unit];

    const cfg = files['Metadata/Slic3r_PE.config']
      ? parseIni(dec.decode(files['Metadata/Slic3r_PE.config'])) : {};
    let palette = buildPalette(cfg);
    let paletteMeta = palette.map(() => ({ virtual:false, mix:null }));

    const fsKey = Object.keys(files).find(k => /full_spectrum\.json$/i.test(k));
    if(fsKey){
      try{
        const r = buildSpectrum(dec.decode(files[fsKey]), palette);
        if(r){ palette = r.pal; paletteMeta = r.meta; }
      }catch(e){ console.warn('full_spectrum.json se nepodařilo přečíst:', e); }
    }

    await step('čtu model');
    const metaOf = name => {
      const i = head.indexOf('name="' + name + '"');
      if(i < 0) return null;
      const a = head.indexOf('>', i) + 1;
      return head.slice(a, head.indexOf('<', a)).trim() || null;
    };
    const paintVersion = metaOf('slic3rpe:MmPaintingVersion');
    const appName = metaOf('Application');

    // rozsahy volumes -> výchozí extruder
    const volRanges = files['Metadata/Slic3r_PE_model.config']
      ? parseModelConfig(dec.decode(files['Metadata/Slic3r_PE_model.config']))
      : new Map();

    // transformace z build items
    const itemT = new Map();
    {
      const bs = text.indexOf('<build');
      const be = text.indexOf('</build>', bs);
      if(bs < 0 || be < 0)
        throw fail('VIEW3MF_INVALID_GEOMETRY', 'A nonempty direct build is required.');
      let p = bs;
      while(p >= 0){
        const i = text.indexOf('<item ', p);
        if(i < 0 || i > be) break;
        const e = text.indexOf('>', i);
        if(e < 0) throw fail('VIEW3MF_INVALID_TRANSFORM', 'A build item is not terminated.');
        const oid = attrStr(text, i, e, 'objectid="');
        const t = attrStr(text, i, e, 'transform="');
        if(!oid) throw fail('VIEW3MF_INVALID_GEOMETRY', 'A build item has no object reference.');
        {
          // One object rendered once cannot represent repeated instances.
          if(itemT.has(oid))
            throw fail('VIEW3MF_UNSUPPORTED_INSTANCES', 'The build repeats one object; repeated instances are not supported.');
          let mat = null;
          if(t !== null){
            mat = t.trim().split(/\s+/).map(xmlNumber);
            if(mat.length !== 12 || mat.some(v => !Number.isFinite(v)))
              throw fail('VIEW3MF_INVALID_TRANSFORM', 'A build item has an invalid transform.');
          }
          itemT.set(oid, mat);
        }
        p = e;
      }
    }
    if(!itemT.size)
      throw fail('VIEW3MF_INVALID_GEOMETRY', 'A nonempty direct build is required.');
    const objectIds = new Set();
    for(const match of text.matchAll(/<object\b[^>]*>/g)){
      if(match[0].endsWith('/>'))
        throw fail('VIEW3MF_INVALID_GEOMETRY', 'A resource object has no supported mesh.');
      objectIds.add(attrStr(match[0], 0, match[0].length - 1, 'id="'));
    }
    for(const id of itemT.keys())
      if(!objectIds.has(id))
        throw fail('VIEW3MF_INVALID_GEOMETRY', 'A build item references a missing mesh object.');

    const pos = growable(1 << 18);
    const exList = [];
    const codeTally = new Map();
    let painted = 0, splits = 0, total = 0, maxExtruder = 1;

    let op = 0, objIndex = 0;
    while(true){
      const os = text.indexOf('<object ', op);
      if(os < 0) break;
      const oe = text.indexOf('</object>', os);
      const objEnd = oe;
      if(objEnd < 0)
        throw fail('VIEW3MF_INVALID_GEOMETRY', 'A mesh object is not terminated.');
      const headEnd = text.indexOf('>', os);
      const id = attrStr(text, os, headEnd, 'id="');
      if(!itemT.has(id)){ op = objEnd; continue; }
      const t = itemT.get(id);
      const ranges = volRanges.get(id) || [];

      await step('objekt ' + (++objIndex) + ': vrcholy');

      const vs = text.indexOf('<vertices>', os);
      const ve = text.indexOf('</vertices>', vs);
      if(vs < os || ve < vs || ve > objEnd)
        throw fail('VIEW3MF_INVALID_GEOMETRY', 'A build object has no supported mesh vertices.');
      const verts = [];
      let p = vs;
      while(true){
        const i = text.indexOf('<vertex ', p);
        if(i < 0 || i > ve) break;
        const e = text.indexOf('/>', i);
        if(e < 0) throw fail('VIEW3MF_INVALID_GEOMETRY', 'A vertex is not terminated.');
        if(verts.length >= LIMITS.vertices)
          throw fail('VIEW3MF_EXCESSIVE_GEOMETRY', 'The model has more than ' + LIMITS.vertices + ' vertices.');
        const vx = attrNum(text, i, e, 'x="'), vy = attrNum(text, i, e, 'y="'), vz = attrNum(text, i, e, 'z="');
        if(!Number.isFinite(vx) || !Number.isFinite(vy) || !Number.isFinite(vz))
          throw fail('VIEW3MF_INVALID_GEOMETRY', 'The model has a vertex with a non-finite coordinate.');
        const vp = applyTransform(t, vx, vy, vz);
        if(!Number.isFinite(vp[0]) || !Number.isFinite(vp[1]) || !Number.isFinite(vp[2])
           || Math.abs(vp[0]) > LIMITS.coordinate || Math.abs(vp[1]) > LIMITS.coordinate
           || Math.abs(vp[2]) > LIMITS.coordinate)
          throw fail('VIEW3MF_INVALID_GEOMETRY', 'The model has a vertex outside the supported coordinate range.');
        verts.push([vp[0]*unitScale, vp[1]*unitScale, vp[2]*unitScale]);
        p = e;
      }

      await step('objekt ' + objIndex + ': trojúhelníky');

      const ts = text.indexOf('<triangles>', ve);
      const te = text.indexOf('</triangles>', ts);
      if(ts < ve || te < ts || te > objEnd)
        throw fail('VIEW3MF_INVALID_GEOMETRY', 'A build object has no supported mesh triangles.');
      p = ts;
      let ti = 0;
      while(true){
        const i = text.indexOf('<triangle ', p);
        if(i < 0 || i > te) break;
        const e = text.indexOf('/>', i);
        if(e < 0) throw fail('VIEW3MF_INVALID_GEOMETRY', 'A triangle is not terminated.');
        const ia = attrNum(text, i, e, 'v1="'), ib = attrNum(text, i, e, 'v2="'), ic = attrNum(text, i, e, 'v3="');
        const code = attrStr(text, i, e, 'slic3rpe:mmu_segmentation="');
        p = e;
        const idx = ti++;
        if(!Number.isInteger(ia) || !Number.isInteger(ib) || !Number.isInteger(ic)
           || ia < 0 || ib < 0 || ic < 0
           || ia >= verts.length || ib >= verts.length || ic >= verts.length)
          throw fail('VIEW3MF_INVALID_GEOMETRY', 'The model has a triangle with invalid vertex indices.');
        const a = verts[ia], b = verts[ib], c = verts[ic];
        total++;
        if(total > LIMITS.triangles)
          throw fail('VIEW3MF_EXCESSIVE_GEOMETRY', 'The model has more than ' + LIMITS.triangles + ' triangles.');

        let base = 1;
        for(const r of ranges) if(idx >= r.first && idx <= r.last) base = r.extruder;

        let pieces;
        if(code !== null){
          painted++;
          const node = decodeSegmentation(code);
          if(codeTally.size < 400) codeTally.set(code, (codeTally.get(code)||0) + 1);
          if(hasSplit(node)) splits++;
          pieces = [];
          tessellate(node, [a,b,c], pieces, 0);
        } else {
          pieces = [{ tri:[a,b,c], state:0 }];
        }

        if(exList.length + pieces.length > LIMITS.triangles)
          throw fail('VIEW3MF_EXCESSIVE_GEOMETRY', 'Painted triangles exceed the ' + LIMITS.triangles + '-triangle preview limit.');
        pos.room(pieces.length * 9);
        for(const pc of pieces){
          const ex = pc.state === 0 ? base : pc.state;
          if(ex > maxExtruder) maxExtruder = ex;
          const [pa,pb,pc2] = pc.tri;
          const n = pos.n;
          pos.a[n]=pa[0];   pos.a[n+1]=pa[1]; pos.a[n+2]=pa[2];
          pos.a[n+3]=pb[0]; pos.a[n+4]=pb[1]; pos.a[n+5]=pb[2];
          pos.a[n+6]=pc2[0];pos.a[n+7]=pc2[1];pos.a[n+8]=pc2[2];
          pos.n += 9;
          exList.push(ex);
        }
      }
      if(!ti)
        throw fail('VIEW3MF_INVALID_GEOMETRY', 'A build object has no mesh triangles.');
      op = objEnd;
    }

    if(!total) throw new Error('V modelu nejsou žádné trojúhelníky.');
    while(palette.length < maxExtruder){
      palette.push('#CCCCCC');
      paletteMeta.push({ virtual:false, mix:null });
    }

    return {
      positions: pos.out().slice(),
      faceExtruder: Int32Array.from(exList),
      palette, paletteMeta,
      stats:{ format:'3MF', total, painted, splits, paintVersion, appName,
              rendered: exList.length, extruders: palette.length,
              virtual: paletteMeta.filter(x => x.virtual).length },
      codeTally,
    };
  }

/* ---------------------------------------------------------------- *
 * Veřejné rozhraní                                                  *
 * ---------------------------------------------------------------- */

function computeBBox(positions) {
  const P = positions;
  if (!P.length) return { min:[0,0,0], max:[0,0,0], size:[0,0,0] };
  let mnx=Infinity, mny=Infinity, mnz=Infinity, mxx=-Infinity, mxy=-Infinity, mxz=-Infinity;
  for (let i = 0; i < P.length; i += 3) {
    if (P[i]   < mnx) mnx = P[i];   if (P[i]   > mxx) mxx = P[i];
    if (P[i+1] < mny) mny = P[i+1]; if (P[i+1] > mxy) mxy = P[i+1];
    if (P[i+2] < mnz) mnz = P[i+2]; if (P[i+2] > mxz) mxz = P[i+2];
  }
  return { min:[mnx,mny,mnz], max:[mxx,mxy,mxz],
           size:[mxx-mnx, mxy-mny, mxz-mnz] };
}

/**
 * @param {File|Blob|ArrayBuffer|Uint8Array} input
 * @param {{name?:string, onStep?:(msg:string)=>void}} [opts]
 */
async function parse(input, opts) {
  opts = opts || {};
  let name = opts.name || '';
  let buffer;

  if (typeof Blob !== 'undefined' && input instanceof Blob) {
    name = name || input.name || '';
    if (input.size > LIMITS.inputBytes)
      throw fail('VIEW3MF_INPUT_TOO_LARGE', 'The file is larger than the 32 MB preview limit.');
    buffer = await input.arrayBuffer();
  } else if (input instanceof ArrayBuffer) {
    buffer = input;
  } else if (ArrayBuffer.isView(input)) {
    buffer = input.buffer.slice(input.byteOffset, input.byteOffset + input.byteLength);
  } else {
    throw new Error('parse() čeká File, Blob, ArrayBuffer nebo TypedArray.');
  }

  if (buffer.byteLength > LIMITS.inputBytes)
    throw fail('VIEW3MF_INPUT_TOO_LARGE', 'The file is larger than the 32 MB preview limit.');

  const model = await parseAny(buffer, name, opts.onStep);
  if (model.positions.length / 9 > LIMITS.triangles)
    throw fail('VIEW3MF_EXCESSIVE_GEOMETRY', 'The model has more than ' + LIMITS.triangles + ' triangles.');
  if (!model.paletteMeta) model.paletteMeta = model.palette.map(() => ({}));
  while (model.paletteMeta.length < model.palette.length) model.paletteMeta.push({});
  model.bbox = computeBBox(model.positions);
  model.name = name;
  return model;
}

const api = {
  parse,
  computeBBox,
  LIMITS,
  // dílčí kusy, kdyby je někdo chtěl samostatně
  readZip, parseAny, parseOBJ, parseMTL,
  parseSTLBinary, parseSTLAscii, isBinarySTL,
  decodeSegmentation, tessellate,
  version: '1.0.0',
};

root.View3mf = Object.assign(root.View3mf || {}, api);
if (typeof module !== 'undefined' && module.exports) module.exports = api;

})(typeof globalThis !== 'undefined' ? globalThis : this);
