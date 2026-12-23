import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import openapiTS, { astToString } from "openapi-typescript";

const scriptDir = path.dirname(fileURLToPath(import.meta.url));
const frontendDir = path.resolve(scriptDir, "..");
const repoRoot = path.resolve(frontendDir, "..");
const exportScript = path.join(repoRoot, "backend", "scripts", "export_openapi.py");
const exportDir = path.join(repoRoot, "tmp", "openapi-export");
const openapiPath = path.join(exportDir, "openapi.json");
const sseSchemaPath = path.join(exportDir, "sse-events.schema.json");
const sseOpenApiPath = path.join(exportDir, "sse-events.openapi.json");
const apiOutPath = path.join(frontendDir, "src", "lib", "api.generated.ts");
const sseOutPath = path.join(frontendDir, "src", "lib", "sse.generated.ts");
const isCheck = process.argv.includes("--check");

function findPython() {
  const candidates = [
    path.join(repoRoot, "backend", ".venv", "Scripts", "python.exe"),
    path.join(repoRoot, "backend", ".venv", "bin", "python"),
    "python3",
    "python",
  ];
  for (const cmd of candidates) {
    if (cmd.includes(path.sep) ? existsSync(cmd) : true) return cmd;
  }
  return "python";
}

function runExport() {
  mkdirSync(exportDir, { recursive: true });
  const python = findPython();
  const result = spawnSync(python, [exportScript, "--out", exportDir], {
    cwd: repoRoot,
    encoding: "utf8",
    stdio: ["ignore", "pipe", "pipe"],
    timeout: 30_000,
  });
  if (result.status !== 0) {
    console.error(`Failed to run export_openapi.py with ${python}`);
    if (result.stderr) console.error(result.stderr.trim());
    if (result.error) console.error(result.error.message);
    process.exit(1);
  }
}

function rewriteDefsRefs(value) {
  if (Array.isArray(value)) return value.map(rewriteDefsRefs);
  if (value !== null && typeof value === "object") {
    const out = {};
    for (const [k, v] of Object.entries(value)) {
      if (k === "$ref" && typeof v === "string" && v.startsWith("#/$defs/")) {
        out[k] = `#/components/schemas/${v.slice("#/$defs/".length)}`;
      } else if (k === "mapping" && v !== null && typeof v === "object" && !Array.isArray(v)) {
        const mapping = {};
        for (const [mk, mv] of Object.entries(v)) {
          mapping[mk] =
            typeof mv === "string" && mv.startsWith("#/$defs/")
              ? `#/components/schemas/${mv.slice("#/$defs/".length)}`
              : mv;
        }
        out[k] = mapping;
      } else {
        out[k] = rewriteDefsRefs(v);
      }
    }
    return out;
  }
  return value;
}

function buildSyntheticSseOpenApi(rawSseSchema) {
  const { $defs = {}, ...root } = rawSseSchema;
  const schemas = {};
  for (const [name, def] of Object.entries($defs)) {
    schemas[name] = rewriteDefsRefs(def);
  }
  schemas[root.title || "SseEventEnvelope"] = rewriteDefsRefs(root);
  return {
    openapi: "3.1.0",
    info: { title: "Fit-Agent SSE Events", version: "1.0.0" },
    paths: {},
    components: { schemas },
  };
}

function normalize(text) {
  return text.replace(/\r\n/g, "\n");
}

function firstDiffLine(expected, actual) {
  const a = normalize(expected).split("\n");
  const b = normalize(actual).split("\n");
  const len = Math.max(a.length, b.length);
  for (let i = 0; i < len; i++) {
    if (a[i] !== b[i]) {
      return `line ${i + 1}:\n  expected: ${JSON.stringify(a[i] ?? "<EOF>")}\n  actual:   ${JSON.stringify(b[i] ?? "<EOF>")}`;
    }
  }
  return "whitespace/encoding difference";
}

async function generateTs(schema) {
  const ast = await openapiTS(schema, { defaultNonNullable: false });
  return normalize(astToString(ast));
}

async function main() {
  runExport();
  const openapiSchema = JSON.parse(readFileSync(openapiPath, "utf8"));
  const sseSchema = JSON.parse(readFileSync(sseSchemaPath, "utf8"));
  const syntheticSse = buildSyntheticSseOpenApi(sseSchema);
  writeFileSync(sseOpenApiPath, `${JSON.stringify(syntheticSse, null, 2)}\n`, "utf8");

  const apiTs = await generateTs(openapiSchema);
  const sseTs = await generateTs(syntheticSse);

  const outputs = [
    [apiOutPath, apiTs],
    [sseOutPath, sseTs],
  ];

  if (isCheck) {
    let drifted = false;
    for (const [outPath, expected] of outputs) {
      const rel = path.relative(repoRoot, outPath);
      if (!existsSync(outPath)) {
        console.error(`[drift] missing generated file: ${rel}`);
        drifted = true;
        continue;
      }
      const actual = normalize(readFileSync(outPath, "utf8"));
      if (actual !== expected) {
        console.error(`[drift] ${rel} is out of date (${firstDiffLine(expected, actual)})`);
        drifted = true;
      }
    }
    if (drifted) {
      console.error("Run `npm run gen:api` inside frontend/ to regenerate.");
      process.exit(1);
    }
    console.log("API & SSE generated types are up to date.");
    return;
  }

  for (const [outPath, content] of outputs) {
    writeFileSync(outPath, content, "utf8");
    console.log(`Generated ${path.relative(repoRoot, outPath)} (${content.length} chars)`);
  }
}

await main();
