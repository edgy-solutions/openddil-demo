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
