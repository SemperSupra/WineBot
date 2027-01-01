// Offline only. Run with Node 20+ from a reviewed checkout without credentials.
const assert = require("node:assert/strict");
const fs = require("node:fs");
const test = require("node:test");
const workflow = fs.readFileSync(".github/workflows/approved-prs-only.yml", "utf8");
const parts = workflow.split("          script: |\n");
assert.equal(parts.length, 2);
assert.doesNotMatch(workflow, /actions\/checkout|\$\{\{/);
const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
const enforce = new AsyncFunction("github", "context", "core", "process", parts[1]);
const env = { UNAPPROVED_LABEL: "deny", UNAPPROVED_PR_COMMENT: "comment",
  APPROVED_ACTORS_FILE: ".github/approved-actors.yml" };

async function trial(collaborator, listed, fork, fault) {
  const writes = [];
  const github = { request: async (route, p) => {
    if (route.includes("/contents/")) {
      assert.equal(p.path, env.APPROVED_ACTORS_FILE);
      if (fault === "missing") return {data: {}};
      if (fault === "offline") throw new Error("unavailable");
      const source = fault === "malformed" ? "users: [other]" :
        fault === "partial" ? "users:\n - other\ninvalid:" :
        "users:\n  - " + (listed ? "sample" : "other");
      return {data: {type:"file", encoding:"base64", content:Buffer.from(source).toString("base64")}};
    }
    if (route.includes("/collaborators/")) {
      if (fault === "unexpected") return {status:200};
      if (collaborator) return {status:204};
      throw Object.assign(new Error("fixture"), {status: fault === "outage" ? 503 : 404});
    }
    if (route.startsWith("GET ") && route.includes("/labels/")) return {};
    assert.equal(p.issue_number ?? p.pull_number, 7);
    writes.push([route.split(" ")[0], p.state ?? p.labels?.[0] ?? p.body]);
  }};
  const pr = {number:7, user:{login:"sample"}, base:{repo:{id:123}},
    head:{repo:{id:fork?456:123,full_name:"Team/demo"}}};
  if (fault === "case-only") pr.user.login = "Sample";
  if (fault === "missing-head") pr.head.repo = null;
  if (fault === "invalid-head") pr.head.repo.id = "123";
  if (fault === "zero-head") pr.head.repo.id = 0;
  if (fault === "wrong-base") pr.base.repo.id = 999;
  if (fault === "empty-login") pr.user.login = "";
  if (fault === "unsafe-number") pr.number = Number.MAX_SAFE_INTEGER + 1;
  const result = enforce(github, {repo:{owner:"team",repo:"demo"},payload:{pull_request:pr,repository:{id:123}}},
    {info(){},warning(){}}, {env});
  if (fault) await assert.rejects(result, /unavailable/);
  else await result;
  assert.deepEqual(writes, fault || collaborator || (listed && !fork) ? [] :
    [["POST","deny"],["POST","comment"],["PATCH","closed"]]);
}

for (const collaborator of [true,false])
  for (const listed of [true,false])
    for (const fork of [true,false])
      test(JSON.stringify({collaborator,listed,fork}), () => trial(collaborator,listed,fork));
for (const fault of ["missing","offline","malformed","partial","unexpected","outage",
  "missing-head","invalid-head","zero-head","wrong-base","empty-login","unsafe-number"])
  test(fault + " fails without writes", () => trial(false,false,false,fault));
test("case-only disagreement requires review without writes", () => trial(false,true,false,"case-only"));
