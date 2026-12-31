// Lint baseline check for the demo frontend.
//
// Runs eslint over the whole frontend (npm run lint) and counts the problems
// PER RULE (ruleId; a problem with no ruleId, e.g. a parse error, counts under
// "(no rule)"). Errors and warnings both count as problems. It compares the
// counts with scripts/frontend-lint-baseline.json and fails when any rule has
// more problems than that rule's baseline (a rule absent from the baseline has
// baseline 0), so moving problems from one rule to another fails even at an
// equal total. It passes when every rule is equal or lower.
//
// After a change that removes problems, lower the baseline:
//   node scripts/frontend-lint-baseline.mjs --write
// (keeps the existing taken_from text unless --taken-from "<text>" is given).
//
// The baseline was taken from master 33ca635 on 2026-12-31.
//
// Options: --baseline <file>, --write, --taken-from "<text>".
// Exit: 0 within baseline, 1 more problems, 2 the linter did not run.
import { spawnSync } from "node:child_process";
import { existsSync, readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const here = path.dirname(fileURLToPath(import.meta.url));
const frontend = path.resolve(here, "..", "frontend");

export function compare(baselineRules, currentRules) {
  const names = [...new Set([...Object.keys(baselineRules), ...Object.keys(currentRules)])].sort();
  const lines = [];
  let ok = true;
  let totalB = 0;
  let totalN = 0;
  for (const rule of names) {
    const b = baselineRules[rule] ?? 0;
    const n = currentRules[rule] ?? 0;
    totalB += b;
    totalN += n;
    if (n > b) ok = false;
    lines.push(`${rule}\tbaseline=${b}\tnow=${n}${n > b ? "\tMORE" : ""}`);
  }
  lines.push(`total\tbaseline=${totalB}\tnow=${totalN}`);
  return { ok, lines };
}

function runLint() {
  const r = spawnSync("npm", ["run", "--silent", "lint", "--", "--format", "json"], {
    cwd: frontend,
    encoding: "utf8",
    maxBuffer: 256 * 1024 * 1024,
    stdio: ["ignore", "pipe", "inherit"],
  });
  let results = null;
  if (!r.error && (r.status === 0 || r.status === 1)) {
    try {
      results = JSON.parse(r.stdout);
    } catch {
      results = null;
    }
  }
  if (!Array.isArray(results)) {
    console.log("lint: the linter did not run");
    process.exit(2);
  }
  return results;
}

function main() {
  const args = process.argv.slice(2);
  const opt = (name) => (args.includes(name) ? args[args.indexOf(name) + 1] : undefined);
  const baselineFile = opt("--baseline") ?? path.join(here, "frontend-lint-baseline.json");
  const results = runLint();
  const current = {};
  const problems = [];
  for (const res of results) {
    for (const m of res.messages) {
      const rule = m.ruleId ?? "(no rule)";
      current[rule] = (current[rule] ?? 0) + 1;
      problems.push({ rule, where: `${path.relative(frontend, res.filePath)}:${m.line}:${m.column}` });
    }
  }
  if (args.includes("--write")) {
    const old = existsSync(baselineFile) ? JSON.parse(readFileSync(baselineFile, "utf8")) : {};
    const rules = Object.fromEntries(Object.entries(current).sort(([a], [b]) => (a < b ? -1 : a > b ? 1 : 0)));
    const taken = opt("--taken-from") ?? old.taken_from ?? "";
    writeFileSync(baselineFile, JSON.stringify({ taken_from: taken, rules }, null, 2) + "\n");
    console.log(`lint: wrote ${baselineFile}, total ${problems.length}`);
    return;
  }
  const baseline = JSON.parse(readFileSync(baselineFile, "utf8")).rules ?? {};
  const { ok, lines } = compare(baseline, current);
  console.log(lines.join("\n"));
  if (ok) {
    console.log("lint: within the baseline");
    return;
  }
  const more = new Set(lines.filter((l) => l.endsWith("\tMORE")).map((l) => l.split("\t")[0]));
  const detail = problems.filter((p) => more.has(p.rule)).slice(0, 200);
  for (const p of detail) console.log(`${p.where}\t${p.rule}`);
  console.log("lint: more problems than the baseline");
  process.exit(1);
}

if (import.meta.url === pathToFileURL(process.argv[1]).href) main();
