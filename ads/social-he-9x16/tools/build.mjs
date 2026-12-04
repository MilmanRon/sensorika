// build.mjs: inline fonts, logo paths and the WhatsApp icon into the ad page.
//   node build.mjs <ad.src.html> <out.html>
import { readFileSync, writeFileSync } from 'node:fs';
import path from 'node:path';

const [, , src, out] = process.argv;
const here = path.dirname(new URL(import.meta.url).pathname);
const repo = '/Users/ronmilman/Documents/Dev/sensorika';
const b64 = f => readFileSync(path.join(here, f)).toString('base64');
const ds = svg => [...svg.matchAll(/<path[^>]*\sd="([^"]+)"/g)].map(m => m[1]);

const markD = ds(readFileSync(`${repo}/src/assets/brand/logo-mark.svg`, 'utf8'));
const logoD = ds(readFileSync(`${repo}/src/assets/brand/logo.svg`, 'utf8'));
const word = logoD.filter(d => !markD.includes(d));
// logo-mark order: coral, purple, teal, amber petals; eye outline, eye pupil, hand, ear, spiral
const [coral, purple, teal, amber, eye1, eye2, hand, ear, spiral] = markD;
const MARK = { coral, purple, teal, amber, eye: [eye1, eye2], hand, ear, spiral, word };
const wa = readFileSync(`${repo}/src/assets/icons/whatsapp.svg`, 'utf8').match(/d="([^"]+)"/)[1];

let html = readFileSync(src, 'utf8')
  .replace('__RUBIK_HE__', b64('rubik-he.woff2'))
  .replace('__RUBIK_LATIN__', b64('rubik-latin.woff2'))
  .replace('__MARK__', JSON.stringify(MARK))
  .replace('__WA__', JSON.stringify(wa));
writeFileSync(out, html);
console.log('built', out, (html.length / 1024).toFixed(0) + ' KB', 'wordmark paths:', word.length);
