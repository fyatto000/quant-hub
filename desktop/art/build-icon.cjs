// Optional artwork build. The app consumes the committed ICO without Node.
// Run with @resvg/resvg-js 2.6.2 on NODE_PATH, from any directory.
const {Resvg} = require('@resvg/resvg-js');
const fs = require('node:fs');
const path = require('node:path');
const read = file => fs.readFileSync(path.join(__dirname, file));
const [regular, small] = ['quant-hub.svg', 'quant-hub-small.svg'].map(read);
const sizes = [16, 20, 24, 28, 32, 36, 40, 48, 56, 60, 64, 72, 80, 96, 128, 256];

// Small icons use a 32-bit DIB and an AND mask for WinForms and shell compatibility.
function bitmap({width, pixels}) {
  const n = width / 4;
  const stride = Math.ceil(n / 32) * 4;
  const size = n*n*4;
  const buf = Buffer.alloc(40 + size + stride*n);
  buf.writeUInt32LE(40,0);
  buf.writeUInt32LE(n,4);
  buf.writeUInt32LE(n*2,8);
  buf.writeUInt16LE(1,12);
  buf.writeUInt16LE(32,14);
  buf.writeUInt32LE(size,20);
  for (let y=0; y<n; y++) for (let x=0; x<n; x++) {
    const j = 40+(y*n+x)*4;
    const sum = [0,0,0,0];
    for (let sy=0; sy<4; sy++) for (let sx=0; sx<4; sx++) {
      const i = (((n-y-1)*4+sy)*width + x*4+sx)*4;
      for (let c=0; c<4; c++) sum[c] += pixels[i+c];
    }
    const a = Math.round(sum[3]/16);
    if (!a) {
      buf[40+size+y*stride+(x>>3)] |= 0x80 >> (x%8);
      continue;
    }
    // resvg pixmaps store premultiplied RGBA, ICO uses straight BGRA.
    for (let k=0; k<3; k++) buf[j+k] = Math.min(255, Math.round(sum[2-k]*255/sum[3]));
    buf[j+3] = a;
  }
  return buf;
}

const header = Buffer.alloc(6 + 16*sizes.length);
header.writeUInt16LE(1,2);
header.writeUInt16LE(sizes.length,4);
let offset = header.length;
const frames = sizes.map((n, i) => {
  const image = new Resvg(n <= 32 ? small : regular, {fitTo:{mode:'width',value:n <= 48 ? n*4 : n}}).render();
  const data = n <= 48 ? bitmap(image) : image.asPng();
  const j = 6 + i*16;
  header[j] = header[j+1] = n%256;
  header.writeUInt16LE(1,j+4);
  header.writeUInt16LE(32,j+6);
  header.writeUInt32LE(data.length,j+8);
  header.writeUInt32LE(offset,j+12);
  offset += data.length;
  return data;
});
fs.writeFileSync(path.join(__dirname, '..', 'QuantHub.ico'), Buffer.concat([header, ...frames]));
