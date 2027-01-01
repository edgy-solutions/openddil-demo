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
// No-rise mode: --no-rise-from <git-ref> does NOT run eslint. It compares the
// change's baseline file (--baseline <file>, default the repo's copy) with the
// copy of scripts/frontend-lint-baseline.json in <git-ref> (the default
// branch) and fails when any rule's count is higher than in the reference (a
// rule absent from the reference counts 0 there). This stops a change from
// passing by raising its own baseline. It fails closed: an unreadable change
// file, an unreadable ref or a reference file that is not JSON exits 2. A ref
// that exists but holds no baseline file yet prints a note and exits 0.
// --repo <dir> names the git repo to read the ref from (default the repo root).
//
// Every count in a baseline file must be a whole number of zero or more, and
// "rules" must be an object of such counts. A file that breaks this fails both
// checks with exit 2 before anything is compared: the change's file in either
// mode, and the reference's file in no-rise mode. Otherwise a count such as
// "many" or {} compares as NaN, so no count is ever above it (or, in the
// draft's file, it is never above the reference), and "9", 1.5, -1 or null
// pass or fail only by JavaScript's coercion.
//
// Options: --baseline <file>, --write, --taken-from "<text>",
//   --no-rise-from <git-ref>, --repo <dir>.
// Exit: 0 within baseline (no-rise: not above the ref), 1 more problems (no-rise:
// a count above the ref), 2 the linter did not run, the baseline file could not
// be read, or a baseline file holds a count that is not a whole number of zero
// or more (no-rise: also the ref could not be read).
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

const BASELINE_PATH = "scripts/frontend-lint-baseline.json";

// What is wrong with a baseline file's "rules": one line per rule whose count
// is not a whole number of zero or more, or one line when "rules" is not an
// object. Empty when every count is usable.
export function countProblems(rules) {
  if (rules === null || typeof rules !== "object" || Array.isArray(rules)) {
    return [`rules is not an object of counts: ${JSON.stringify(rules)}`];
  }
  return Object.keys(rules)
    .sort()
    .filter((rule) => !(Number.isInteger(rules[rule]) && rules[rule] >= 0))
    .map((rule) => `${rule}\tnot a whole number of zero or more: ${JSON.stringify(rules[rule])}`);
}

function refuseBadCounts(rules, which) {
  const bad = countProblems(rules);
  if (bad.length === 0) return;
  console.log(bad.join("\n"));
  console.log(`lint: ${which} holds a count that is not a whole number of zero or more`);
  process.exit(2);
}

// Decision for the no-rise mode, without git: reference rules against the
// change's rules. Returns { ok, lines } with the header line first.
export function noRise(refRules, changeRules, ref) {
  const { ok, lines } = compare(refRules, changeRules);
  return { ok, lines: [`lint: baseline file against ${ref}`, ...lines] };
}

function git(repo, args) {
  return spawnSync("git", args, { cwd: repo, encoding: "utf8", maxBuffer: 64 * 1024 * 1024 });
}

function runNoRise(ref, baselineFile, repo) {
  let change;
  try {
    change = JSON.parse(readFileSync(baselineFile, "utf8")).rules ?? {};
  } catch {
    console.log("lint: cannot read the baseline file");
    process.exit(2);
  }
  refuseBadCounts(change, "the baseline file");
  if (git(repo, ["cat-file", "-e", `${ref}^{commit}`]).status !== 0) {
    console.log(`lint: cannot read ${ref}; the default branch's baseline is unknown`);
    process.exit(2);
  }
  if (git(repo, ["cat-file", "-e", `${ref}:${BASELINE_PATH}`]).status !== 0) {
    console.log(`lint: ${ref} has no baseline file yet; nothing to compare`);
    process.exit(0);
  }
  const shown = git(repo, ["show", `${ref}:${BASELINE_PATH}`]);
  let reference;
  try {
    if (shown.status !== 0) throw new Error("show failed");
    reference = JSON.parse(shown.stdout).rules ?? {};
  } catch {
    console.log(`lint: the baseline file in ${ref} is not readable JSON`);
    process.exit(2);
  }
  refuseBadCounts(reference, `the baseline file in ${ref}`);
  const { ok, lines } = noRise(reference, change, ref);
  console.log(lines.join("\n"));
  if (ok) {
    console.log(`lint: the baseline file is not above ${ref}`);
    process.exit(0);
  }
  console.log(`lint: the baseline file raises a count above ${ref}`);
  process.exit(1);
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
  if (args.includes("--no-rise-from")) {
    runNoRise(opt("--no-rise-from"), baselineFile, opt("--repo") ?? path.resolve(here, ".."));
  }
  let baseline = null;
  if (!args.includes("--write")) {
    try {
      baseline = JSON.parse(readFileSync(baselineFile, "utf8")).rules ?? {};
    } catch {
      console.log("lint: cannot read the baseline file");
      process.exit(2);
    }
    refuseBadCounts(baseline, "the baseline file");
  }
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
