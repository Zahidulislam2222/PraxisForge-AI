import { createHash } from "node:crypto";
import { readdir, readFile, writeFile } from "node:fs/promises";
import { join } from "node:path";

// Recompute the CSP from the exact export, including all route payloads.
async function htmlFiles(directory) {
  const entries = await readdir(directory, { withFileTypes: true });
  const groups = await Promise.all(
    entries.map((entry) =>
      entry.isDirectory()
        ? htmlFiles(join(directory, entry.name))
        : Promise.resolve(
            entry.name.endsWith(".html") ? [join(directory, entry.name)] : [],
          ),
    ),
  );
  return groups.flat();
}
const hashes = new Set();
let inlineCount = 0;
for (const file of await htmlFiles("out")) {
  const html = await readFile(file, "utf8");
  for (const match of html.matchAll(
    /<script\b([^>]*)>([\s\S]*?)<\/script>/gi,
  )) {
    if (/\bsrc\s*=/i.test(match[1]) || !match[2]) continue;
    hashes.add(
      `'sha256-${createHash("sha256").update(match[2]).digest("base64")}'`,
    );
    inlineCount++;
  }
}
if (!inlineCount)
  throw new Error(
    "Export contains no inline payloads; verify the export path.",
  );
const path = "deploy/headers.conf";
const previous = await readFile(path, "utf8");
// nginx refuses a single directive parameter longer than 4 KB, and a static export carries
// one hash per distinct inline payload. Hashes therefore go into chunked variables that the
// policy header concatenates; each chunk stays well under the limit.
const CHUNK_CHARACTERS = 3000;
const chunks = [];
for (const hash of [...hashes].sort()) {
  const last = chunks.at(-1);
  if (last && last.length + hash.length + 1 <= CHUNK_CHARACTERS)
    chunks[chunks.length - 1] = `${last} ${hash}`;
  else chunks.push(hash);
}
const body = previous
  .split("\n")
  .filter((line) => !line.startsWith("set $csp_scripts_"))
  .join("\n");
const variables = chunks.map(
  (chunk, index) => `set $csp_scripts_${index} "${chunk}";`,
);
const replaced = body.replace(
  /script-src [^;]+;/,
  `script-src 'self' ${chunks.map((_, index) => `$csp_scripts_${index}`).join(" ")};`,
);
if (!/script-src [^;]+;/.test(body))
  throw new Error("CSP template missing script-src.");
await writeFile(path, [...variables, replaced].join("\n"));
console.log(
  `CSP prepared: ${inlineCount} inline scripts, ${hashes.size} unique hashes in ${chunks.length} chunks.`,
);
