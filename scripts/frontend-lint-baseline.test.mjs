import test from "node:test";
import assert from "node:assert";
import { compare } from "./frontend-lint-baseline.mjs";

test("equal passes", () => {
  const r = compare({ a: 2, b: 1 }, { a: 2, b: 1 });
  assert.equal(r.ok, true);
  assert.ok(r.lines.every((l) => !l.endsWith("MORE")));
});

test("below in one rule passes", () => {
  const r = compare({ a: 2, b: 1 }, { a: 1, b: 1 });
  assert.equal(r.ok, true);
});

test("above in one rule fails and marks that rule", () => {
  const r = compare({ a: 2, b: 1 }, { a: 2, b: 2 });
  assert.equal(r.ok, false);
  assert.ok(r.lines.find((l) => l.startsWith("b\t")).endsWith("\tMORE"));
  assert.ok(!r.lines.find((l) => l.startsWith("a\t")).endsWith("MORE"));
});

test("a new rule absent from the baseline fails", () => {
  const r = compare({ a: 1 }, { a: 1, c: 1 });
  assert.equal(r.ok, false);
  assert.equal(r.lines[1], "c\tbaseline=0\tnow=1\tMORE");
});

test("one rule down and another up at an equal total fails", () => {
  const r = compare({ a: 3, b: 1 }, { a: 2, b: 2 });
  assert.equal(r.ok, false);
  assert.equal(r.lines.at(-1), "total\tbaseline=4\tnow=4");
});

test("total line numbers", () => {
  const r = compare({ a: 3, b: 1 }, { a: 1, c: 5 });
  assert.equal(r.lines.at(-1), "total\tbaseline=4\tnow=6");
});

// --- --no-rise-from, against a throwaway git repo ---
import { spawnSync } from "node:child_process";
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const script = path.join(path.dirname(fileURLToPath(import.meta.url)), "frontend-lint-baseline.mjs");
const REL = "scripts/frontend-lint-baseline.json";

function sh(cwd, args) {
  const r = spawnSync("git", args, { cwd, encoding: "utf8" });
  assert.equal(r.status, 0, r.stderr);
  return r.stdout.trim();
}

// Builds a repo whose one commit holds refText (or no baseline file when null).
function withRepo(refText, fn) {
  const dir = mkdtempSync(path.join(os.tmpdir(), "lintbase-"));
  try {
    sh(dir, ["init", "-q"]);
    sh(dir, ["config", "user.name", "t"]);
    sh(dir, ["config", "user.email", "t@example.invalid"]);
    sh(dir, ["config", "commit.gpgsign", "false"]);
    if (refText === null) {
      writeFileSync(path.join(dir, "other.txt"), "x\n");
      sh(dir, ["add", "other.txt"]);
    } else {
      mkdirSync(path.join(dir, "scripts"));
      writeFileSync(path.join(dir, REL), refText);
      sh(dir, ["add", REL]);
    }
    sh(dir, ["commit", "-q", "-m", "ref"]);
    fn(dir, sh(dir, ["rev-parse", "HEAD"]));
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}

const file = (rules) => JSON.stringify({ taken_from: "t", rules }) + "\n";

function run(dir, ref, changeRules) {
  const f = path.join(dir, "change.json");
  writeFileSync(f, typeof changeRules === "string" ? changeRules : file(changeRules));
  const r = spawnSync("node", [script, "--no-rise-from", ref, "--baseline", f, "--repo", dir], { encoding: "utf8" });
  return { code: r.status, out: r.stdout };
}

test("no-rise: equal to the reference exits 0", () => {
  withRepo(file({ a: 2, b: 1 }), (dir, sha) => {
    const r = run(dir, sha, { a: 2, b: 1 });
    assert.equal(r.code, 0);
    assert.match(r.out, /lint: the baseline file is not above /);
  });
});

test("no-rise: one rule lower exits 0", () => {
  withRepo(file({ a: 2, b: 1 }), (dir, sha) => {
    assert.equal(run(dir, sha, { a: 1, b: 1 }).code, 0);
  });
});

test("no-rise: one rule higher exits 1 and marks it MORE", () => {
  withRepo(file({ a: 2, b: 1 }), (dir, sha) => {
    const r = run(dir, sha, { a: 2, b: 2 });
    assert.equal(r.code, 1);
    assert.ok(r.out.split("\n").find((l) => l.startsWith("b\t")).endsWith("MORE"));
    assert.match(r.out, /lint: the baseline file raises a count above /);
  });
});

test("no-rise: a rule absent from the reference exits 1", () => {
  withRepo(file({ a: 1 }), (dir, sha) => {
    const r = run(dir, sha, { a: 1, c: 1 });
    assert.equal(r.code, 1);
    assert.ok(r.out.split("\n").find((l) => l.startsWith("c\t")).endsWith("MORE"));
  });
});

test("no-rise: one down and another up at an equal total exits 1", () => {
  withRepo(file({ a: 3, b: 1 }), (dir, sha) => {
    const r = run(dir, sha, { a: 2, b: 2 });
    assert.equal(r.code, 1);
    assert.ok(r.out.includes("total\tbaseline=4\tnow=4"));
  });
});

test("no-rise: a ref that does not exist exits 2", () => {
  withRepo(file({ a: 1 }), (dir) => {
    const r = run(dir, "0123456789abcdef0123456789abcdef01234567", { a: 1 });
    assert.equal(r.code, 2);
    assert.match(r.out, /cannot read 0123456789abcdef.*baseline is unknown/);
  });
});

test("no-rise: a ref with no baseline file exits 0 with a note", () => {
  withRepo(null, (dir, sha) => {
    const r = run(dir, sha, { a: 9 });
    assert.equal(r.code, 0);
    assert.match(r.out, /has no baseline file yet; nothing to compare/);
  });
});

test("no-rise: a reference file that is not JSON exits 2", () => {
  withRepo("not json\n", (dir, sha) => {
    assert.equal(run(dir, sha, { a: 1 }).code, 2);
  });
});

test("no-rise: an unreadable change file exits 2", () => {
  withRepo(file({ a: 1 }), (dir, sha) => {
    const r = run(dir, sha, "not json");
    assert.equal(r.code, 2);
    assert.match(r.out, /lint: cannot read the baseline file/);
  });
});
