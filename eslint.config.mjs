// ESLint for the scripts of the interface: no build step and no package to install in the project.
//   npx eslint@9.39.5
// The scripts of a page share their top-level names, as with any <script>: they are read from the files themselves.
import { readdirSync, readFileSync } from "node:fs";

const DIR = new URL("src/taxonero/static/js/", import.meta.url);
const PUBLIC = ["public.js"];   // public.html: a page of its own
const APP = readdirSync(DIR).filter(f => f.endsWith(".js") && !PUBLIC.includes(f));

const names = files => Object.fromEntries(files.flatMap(f => {
  const code = readFileSync(new URL(f, DIR), "utf8");
  const functions = [...code.matchAll(/^(?:async )?function\*? ([\w$]+)/gm)].map(m => m[1]);
  // const A = 1, b = [2, 3]; let c, d; const { e, f } = …: every name followed by "=", "," or ";" (one too many does no harm)
  const variables = [...code.matchAll(/^(?:const|let|var) (.*)/gm)].flatMap(m => [...m[1].matchAll(/(?:^|, |\{ )([\w$]+)(?= =|,|;| \})/g)].map(x => x[1]));
  return [...functions, ...variables].filter(n => !/^\d/.test(n));
}).map(n => [n, "writable"]));

const BROWSER = Object.fromEntries(`window document navigator location history localStorage sessionStorage matchMedia innerWidth innerHeight scrollX
  scrollY scrollTo scrollBy fetch console alert confirm prompt setTimeout clearTimeout setInterval clearInterval requestAnimationFrame
  cancelAnimationFrame getComputedStyle addEventListener removeEventListener devicePixelRatio performance crypto CSS URL URLSearchParams Blob File
  FileReader FormData Headers Image Audio AbortController AbortSignal IntersectionObserver ResizeObserver MutationObserver Node Element HTMLElement Event
  KeyboardEvent MouseEvent PointerEvent CustomEvent DOMParser DOMRect queueMicrotask structuredClone`.split(/\s+/).map(n => [n, "readonly"]));
const LIBRARIES = { L: "readonly", Annotorious: "readonly", Panzoom: "readonly" };   // static/vendor

const rules = {   // few rules, those that point at real mistakes (like ruff in pyproject.toml)
  "no-undef": "error", "no-unused-vars": ["error", { vars: "local", args: "none", caughtErrors: "none" }], "no-redeclare": ["error", { builtinGlobals: false }],
  "no-const-assign": "error", "no-dupe-keys": "error", "no-dupe-args": "error", "no-dupe-else-if": "error", "no-duplicate-case": "error",
  "no-unreachable": "error", "no-self-assign": "error", "no-self-compare": "error", "no-func-assign": "error", "no-import-assign": "error",
  "no-cond-assign": "error", "no-unsafe-negation": "error", "no-unsafe-optional-chaining": "error", "no-sparse-arrays": "error",
  "no-invalid-regexp": "error", "no-loss-of-precision": "error", "use-isnan": "error", "valid-typeof": "error", "getter-return": "error",
};
const script = (files, globals) => ({ files: files.map(f => `src/taxonero/static/js/${f}`), rules,
  languageOptions: { ecmaVersion: 2024, sourceType: "script", globals: { ...BROWSER, ...LIBRARIES, ...globals } } });

export default [
  { ignores: ["**/*", "!src/", "!src/taxonero/", "!src/taxonero/static/", "!src/taxonero/static/js/", "!src/taxonero/static/js/*.js"] },
  script(APP, names(APP)),
  script(PUBLIC, names(PUBLIC)),
];
