"""Bounded Python function edits in two isolated Git worktrees."""
import ast
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys


class CodeError(Exception):
    pass


def check(ok, reason):
    if not ok:
        raise CodeError(reason)


def function(source, name):
    matches = [node for node in ast.parse(source).body
               if isinstance(node, ast.FunctionDef) and node.name == name]
    check(len(matches) == 1, "Choose one existing top-level function")
    node = matches[0]
    a = node.args
    check(not (node.decorator_list or a.vararg or a.kwarg or a.kwonlyargs or a.posonlyargs
               or a.defaults or node.returns or any(arg.annotation for arg in a.args)
               or getattr(node, "type_params", [])), "Choose a plain, unannotated function")
    return node


def replace_function(source, original, proposed):
    """Rebuild from a small AST subset so unparsed source cannot inject extra edits."""
    tree = ast.parse(proposed)
    check(len(tree.body) == 1, "Only one function is allowed")
    new = function(proposed, original.name)
    check(ast.dump(new.args) == ast.dump(original.args), "Signature changed")
    allowed = (ast.FunctionDef, ast.arguments, ast.arg, ast.Return, ast.If, ast.Assign,
               ast.Name, ast.Load, ast.Store, ast.Constant, ast.Compare, ast.Eq, ast.NotEq,
               ast.Gt, ast.GtE, ast.Lt, ast.LtE, ast.Is, ast.IsNot, ast.In, ast.NotIn,
               ast.BoolOp, ast.And, ast.Or, ast.UnaryOp, ast.Not, ast.USub, ast.IfExp,
               ast.Tuple, ast.List, ast.Set, ast.Subscript, ast.Slice, ast.Call, ast.Attribute)
    names = {a.arg for a in new.args.args}
    methods = {"lower", "upper", "casefold", "strip", "startswith", "endswith",
               "isascii", "isdigit", "isalpha", "isalnum", "isdecimal", "replace"}
    nodes = list(ast.walk(new))
    check(len(nodes) <= 240, "Change too complex")
    for node in nodes:
        check(isinstance(node, allowed), "Unsupported operation in proposed code")
        if isinstance(node, ast.Assign):
            check(len(node.targets) == 1 and isinstance(node.targets[0], ast.Name),
                  "Only simple local assignments are allowed")
            names.add(node.targets[0].id)
        if isinstance(node, ast.Attribute):
            check(node.attr in methods, "Unsupported method")
        if isinstance(node, ast.Call):
            check(isinstance(node.func, ast.Attribute) or
                  (isinstance(node.func, ast.Name) and node.func.id == "len"),
                  "Unsupported function call")
    check("len" not in names, "Shadowed builtin")
    check(all(n.id in names | {"len"} for n in nodes if isinstance(n, ast.Name)),
          "Only parameters and locals may be referenced")
    lines = source.splitlines(keepends=True)
    rebuilt = "".join(lines[:original.lineno - 1]) + ast.unparse(new) + "\n"
    rebuilt += "".join(lines[original.end_lineno:])
    compile(rebuilt, "<candidate>", "exec")
    return rebuilt


RUNNER = """
import importlib, json, sys, unittest
sys.path.insert(0, '.')
module, name, cases = json.load(sys.stdin)
suite = unittest.defaultTestLoader.discover('.')
result = unittest.TextTestRunner(verbosity=1).run(suite)
if not result.wasSuccessful() or result.testsRun <= len(result.skipped):
    sys.exit(2)
fn = getattr(importlib.import_module(module), name)
failed = []
for index, case in enumerate(cases):
    actual = fn(*case['args'])
    if type(actual) is not type(case['expected']) or actual != case['expected']:
        failed.append(index)
print(json.dumps(dict(tests=result.testsRun, skipped=len(result.skipped), failed=failed)))
"""


class CodeJob:
    def __init__(self, repo, target, cases):
        self.repo = Path(repo).resolve(strict=True)
        check(re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*:[A-Za-z][A-Za-z0-9_]*", target or ""),
              "Use module:function for a top-level Python module")
        self.module, self.name = target.split(":")
        self.file = self.module + ".py"
        check(not self.module.startswith("test"), "Test files are not editable")
        self.cases = json.loads(Path(cases).read_text(encoding="utf-8-sig"))
        check(isinstance(self.cases, list) and 1 <= len(self.cases) <= 40
              and len(json.dumps(self.cases)) <= 4000, "Use 1-40 small cases")
        for case in self.cases:
            check(isinstance(case, dict) and set(case) == {"args", "expected"}
                  and isinstance(case["args"], list), "Invalid acceptance case")
        self.env = {k: os.environ[k] for k in
                    "SYSTEMROOT WINDIR TEMP TMP PATH PATHEXT COMSPEC LANG".split() if k in os.environ}

    def git(self, cwd, *args):
        result = subprocess.run(["git", "-c", "core.hooksPath=" + str(self.hooks),
                                 "-c", "core.fsmonitor=false", *args], cwd=cwd,
                                capture_output=True, env=self.env, timeout=45)
        check(result.returncode == 0, "Git failed during " + args[0])
        return result.stdout.decode("utf8").strip()

    def tests(self, folder, label):
        data = json.dumps([self.module, self.name, self.cases])
        result = subprocess.run([sys.executable, "-I", "-B", "-c", RUNNER],
                                input=data.encode(), env=self.env, cwd=folder,
                                capture_output=True, timeout=60)
        (self.path / (label + ".log")).write_bytes(result.stderr + result.stdout)
        check(result.returncode == 0, label + " unit tests failed or empty")
        return json.loads(result.stdout.splitlines()[-1])

    def clean(self, folder, commit):
        check(self.git(folder, "rev-parse", "HEAD") == commit and not
              self.git(folder, "status", "--porcelain", "--ignored", "-uall"),
              "Unexpected changes in isolated checkout")

    def execute(self, order, body, mid, worker, reviewer, deliver, rules):
        self.path = order.path
        self.hooks = self.path / "empty-hooks"
        self.hooks.mkdir()
        check(Path(self.git(self.repo, "rev-parse", "--show-toplevel")).samefile(self.repo),
              "Specify the repository root")
        check(not self.path.is_relative_to(self.repo), "Orders must be outside the target repo")
        base = self.git(self.repo, "rev-parse", "HEAD")
        branch = "courier/" + order.id
        build, review = self.path / "build", self.path / "review"
        order.update("baseline", base=base, branch=branch, worker=worker, reviewer=reviewer)
        self.git(self.repo, "worktree", "add", "-b", branch, str(build), base)
        file = build / self.file
        check(file.is_file() and not file.is_symlink() and file.resolve().parent == build.resolve(),
              "Choose a tracked regular module")
        source = file.read_text(encoding="utf8")
        original = function(source, self.name)
        snippet = ast.get_source_segment(source, original)
        check(len(snippet) <= 3000, "Function too large")
        check(all(len(case["args"]) == len(original.args.args) for case in self.cases),
              "Case arity mismatch")
        baseline = self.tests(build, "baseline")
        self.clean(build, base)
        check(baseline["failed"], "Baseline already passes all cases")
        payload = dict(task=body, function=snippet, cases=self.cases, baseline=baseline)
        order.update("implementing", baseline=baseline)
        prefix = "PATCH " + mid
        prompt = (rules + "Write one complete replacement Python function with exactly the original "
                  "signature. Use only simple local assignments, if, return, comparisons, booleans, "
                  "literal containers, slicing, len and basic string methods (upper, lower, strip, "
                  "startswith, endswith, isascii, isdigit, isalnum, replace). No imports, regex, "
                  "operators like + or *, loops, comprehensions, annotations, decorators or fences. "
                  "First line exactly " + prefix + " then a newline and the raw function.\n" +
                  json.dumps(payload))
        raw = deliver(worker, prompt, lambda a: a.startswith(prefix + "\n") and len(a) <= 4500)
        proposed = raw[len(prefix):].strip()
        (self.path / "proposal.txt").write_text(proposed, encoding="utf8")
        changed = replace_function(source, original, proposed)
        check(changed != source, "No change")
        self.clean(build, base)
        file.write_text(changed, encoding="utf8")
        order.update("testing")
        tested = self.tests(build, "candidate")
        check(not tested["failed"] and tested["tests"] == baseline["tests"]
              and tested["skipped"] == baseline["skipped"], "Candidate failed acceptance")
        check(file.read_text(encoding="utf8") == changed, "Candidate changed during testing")
        self.git(build, "add", "--", self.file)
        self.git(build, "-c", "user.name=Courier", "-c", "user.email=courier@localhost.invalid",
                 "commit", "--no-gpg-sign", "-m", "Implement " + self.name + " work order")
        sha = self.git(build, "rev-parse", "HEAD")
        self.clean(build, sha)
        check(self.git(build, "diff", "--name-only", base, sha) == self.file,
              "Unexpected commit scope")
        self.git(self.repo, "worktree", "add", "--detach", str(review), sha)
        self.clean(review, sha)
        check((review / self.file).read_text(encoding="utf8") == changed,
              "Review checkout differs from candidate")
        repeated = self.tests(review, "review")
        self.clean(review, sha)
        check(repeated == tested, "Review test mismatch")
        diff = self.git(review, "diff", "--no-ext-diff", "--no-textconv", base, sha)
        check(0 < len(diff) <= 6000, "Review diff outside size limit")
        (self.path / "change.diff").write_text(diff + "\n", encoding="utf8")
        order.update("reviewing", commit=sha, candidate=tested, review_tests=repeated)
        payload.update(diff=diff, commit=sha, candidate=tested, review_tests=repeated)
        header = "REVIEW " + mid + " " + sha + " "
        prompt = (rules + "Independently review this exact Git diff against the request. "
                  "Check correctness, regressions, edge cases and test coverage. Reject material flaws. "
                  "Reply on one line with " + header + "then APPROVE or REJECT, then a space and "
                  "specific reasoning. No code fences.\n" + json.dumps(payload))
        answer = deliver(reviewer, prompt, lambda a: a.startswith(header))
        match = re.fullmatch(r"(APPROVE|REJECT) (.{8,2000})", answer[len(header):])
        check(match, "Invalid review response")
        (self.path / "review.txt").write_text(answer + "\n", encoding="utf8")
        self.clean(build, sha)
        self.clean(review, sha)
        check(self.git(build, "rev-parse", "refs/heads/" + branch) == sha, "Branch moved")
        approved = match[1] == "APPROVE"
        order.update("approved" if approved else "rejected", verdict=match[1])
        check(approved, "Reviewer rejected the candidate. See review.txt")
