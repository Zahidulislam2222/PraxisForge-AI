// Render the public docs/ folder and BUILD-PLAN.md into a static documentation
// site for the Azure Static Web Apps Free profile. Public content only: it reads
// nothing outside docs/, the build plan, the public status file and the
// repository URL in config/frontend.json.
import {
  mkdirSync,
  readFileSync,
  readdirSync,
  writeFileSync,
  existsSync,
} from "node:fs";
import { join, basename } from "node:path";
import { marked } from "marked";

const root = process.cwd();
const out = join(root, process.argv[2] ?? "build/docs-site");
const statusFile = join(root, "docs", "status.json");
// The public repository that repository-relative links point to (config/frontend.json owns it).
const repository = JSON.parse(
  readFileSync(join(root, "config", "frontend.json"), "utf8"),
).external.repository.replace(/\/$/, "");
mkdirSync(out, { recursive: true });

const pages = readdirSync(join(root, "docs"))
  .filter((name) => name.endsWith(".md"))
  .map((name) => ({
    source: join(root, "docs", name),
    slug: name === "README.md" ? "index" : basename(name, ".md"),
  }));
pages.push({ source: join(root, "BUILD-PLAN.md"), slug: "build-plan" });

const escape = (text) =>
  text.replace(
    /[&<>"']/g,
    (c) =>
      ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[
        c
      ],
  );
// Raw HTML inside markdown is escaped, so a docs edit cannot inject script.
marked.use({ renderer: { html: ({ text }) => escape(text) } });

const nav = pages
  .map(
    (page) =>
      `<a href="/${page.slug === "index" ? "" : page.slug}">${escape(page.slug === "index" ? "Home" : page.slug.replaceAll("-", " "))}</a>`,
  )
  .join("");
const shell = (
  title,
  body,
) => `<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>${escape(title)} · PraxisForge AI docs</title><link rel="stylesheet" href="/style.css"></head>
<body><header><strong>PraxisForge AI</strong> documentation</header><nav aria-label="Documents">${nav}<a href="/status">status</a></nav><main id="main">${body}</main>
<footer>PraxisForge AI engineering documentation. Live and planned work are labelled separately. Generated from the public repository.</footer></body></html>`;

for (const page of pages) {
  const markdown = readFileSync(page.source, "utf8")
    // A link to a page this site renders (a docs/ page or the build plan) stays on the site.
    .replace(
      /\]\((?!https?:)(?:\.\/)?((?:\.\.\/|docs\/)?[^)#/]+)\.md(#[^)]*)?\)/g,
      (link, target, hash = "") => {
        const name = basename(target);
        const fromRoot = page.slug === "build-plan";
        const inDocs = fromRoot
          ? target.startsWith("docs/")
          : !target.startsWith("../");
        if (name === "BUILD-PLAN") return `](/build-plan${hash})`;
        if (!inDocs) return link;
        return `](/${name === "README" ? "" : name}${hash})`;
      },
    )
    // Any other repository-relative link points at the public repository.
    .replace(/\]\((?!https?:|\/|#|mailto:)([^)\s]+)\)/g, (_m, target) => {
      const base = page.slug === "build-plan" ? "" : "docs/";
      const path = new URL(target, `https://x/${base}`).pathname.slice(1);
      return `](${repository}/blob/main/${path})`;
    });
  const title = markdown.match(/^#\s+(.+)$/m)?.[1] ?? page.slug;
  writeFileSync(
    join(out, `${page.slug}.html`),
    shell(title, marked.parse(markdown)),
  );
}

const status = existsSync(statusFile)
  ? JSON.parse(readFileSync(statusFile, "utf8"))
  : { phases: [] };
const rows = status.phases
  .map(
    (p) =>
      `<tr><td>${escape(String(p.phase))}</td><td>${escape(p.name)}</td><td>${escape(p.state)}</td><td>${escape(p.evidence)}</td></tr>`,
  )
  .join("");
writeFileSync(
  join(out, "status.html"),
  shell(
    "Phase status",
    `<h1>Phase status</h1><p>Updated ${escape(status.updated ?? "unknown")}. Each state is backed by recorded evidence; Blocked and Deferred items are listed, not hidden.</p>
<table><thead><tr><th>Phase</th><th>Name</th><th>State</th><th>Evidence</th></tr></thead><tbody>${rows}</tbody></table>`,
  ),
);
writeFileSync(
  join(out, "style.css"),
  `body{margin:0;font:16px/1.6 system-ui,sans-serif;color:#20211d;background:#f5f3ed}header{padding:16px 24px;background:#151714;color:#fffefa}
nav{display:flex;flex-wrap:wrap;gap:8px 16px;padding:12px 24px;border-bottom:1px solid #dcdad1;text-transform:capitalize}nav a{color:#9e4f30}
main{max-width:860px;margin:0 auto;padding:24px}table{border-collapse:collapse;width:100%;display:block;overflow-x:auto}th,td{border:1px solid #dcdad1;padding:6px 8px;text-align:left;vertical-align:top}
pre{overflow-x:auto;background:#eeece4;padding:12px}code{font-family:"Courier New",monospace}a:focus-visible{outline:2px solid #9e4f30;outline-offset:3px}footer{padding:24px;color:#62645c;text-align:center}`,
);
writeFileSync(
  join(out, "staticwebapp.config.json"),
  JSON.stringify(
    {
      navigationFallback: { rewrite: "/index.html" },
      globalHeaders: {
        "Content-Security-Policy":
          "default-src 'self'; style-src 'self'; img-src 'self'; script-src 'none'; frame-ancestors 'none'; base-uri 'none'",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
      },
    },
    null,
    2,
  ),
);
console.log(`docs site: ${pages.length + 1} pages -> ${out}`);
