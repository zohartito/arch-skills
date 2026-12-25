#!/usr/bin/env python3
"""Build the `claude plugin eval` suite and summarize its results without starting Claude.

  build      write evals/plugin-eval/ from triggers.csv rows plus the content cases below
  check      exit 1 if the files on disk differ from what `build` would write
  summarize  turn an aggregate-result.json into a redacted JSON and a Markdown table, then
             exit 2 unless validate-results would accept it
  validate-results  print a JSON validity verdict (coverage, arms, graders, errors, repeats); exit 2 if unusable
"""

import argparse
import json
from pathlib import Path, PurePosixPath
import sys

from eval_common import ROOT, scrub_paths as scrub
from run_triggers import load_rows

SUITE = ROOT / "evals/plugin-eval"
SUITE_SKILLS = ("sheet-review", "bambu-print-recipes", "sun-study", "physical-model-prep")
SMOKE = {"sheet-review-pos-r01", "sheet-review-neg-r45", "sheet-review-content-hairline-small-text",
         "bambu-print-recipes-pos-r04", "bambu-print-recipes-neg-r48", "bambu-print-recipes-content-railing-supports"}

CONTENT = {
    "sheet-review": [
        ("hairline-small-text",
         "my exported 36x24 board pdf has some linework at 0.05 pt and a few labels set at 5 pt. "
         "will those print, and what limits should i hold them to?",
         [("hairline-limit", "regex", {"pattern": r"0\.1\s*pt", "flags": "i"}),
          ("text-limit", "regex", {"pattern": r"\b6\s*(?:pt|point)", "flags": "i"}),
          ("verdict", "llm", "PASS if the reply says the 0.05 pt strokes are hairlines below 0.1 pt that may vanish "
           "in print AND says the 5 pt labels are below a 6 pt minimum text size.\n"
           "FAIL if it says either one is fine as is, or gives no numeric limit for one of them.")]),
        ("placed-scale",
         "in my indesign board a floor plan labelled 1/8\" = 1'-0\" is placed at 85%. the exported pdf looks fine. "
         "is the sheet ready to submit?",
         [("verdict", "llm", "PASS if the reply says the drawing no longer matches its stated 1/8\" = 1'-0\" scale "
           "because it is placed at 85%, and that the label must be recomputed or the drawing placed at 100% "
           "before the sheet is called ready.\n"
           "FAIL if it calls the sheet ready, or treats the 85% placement as harmless.")]),
        ("review-status",
         "i checked most tiles of my board but skipped two, and the preflight shows one FAIL for a font that is "
         "not embedded. write the review status i should send my partner.",
         [("not-checked-column", "regex", {"pattern": r"not checked", "flags": "i"}),
          ("verdict", "llm", "PASS if the status says the sheet is NOT ready, names the open font-embedding FAIL "
           "and the two unreviewed tiles, and separates what a script verified from what was seen by eye and "
           "what was not checked.\n"
           "FAIL if it calls the sheet ready or done, or omits the FAIL or the skipped tiles.")]),
    ],
    "bambu-print-recipes": [
        ("garden-table-orientation",
         "how should i orient the 1/8 inch garden table and benches on the a1 bed, and do they need supports?",
         [("upside-down", "regex", {"pattern": r"upside[- ]down|(?:top|seat)s?\b[^.\n]{0,30}\b(?:down|on the (?:bed|plate))",
                                    "flags": "i"}),
          ("verdict", "llm", "PASS if the reply says to print the table and benches upside down (top or seat on the "
           "bed) with no supports.\n"
           "FAIL if it prints them upright on their legs, or recommends supports under them.")]),
        ("railing-supports",
         "tree supports keep touching the terrace railing pickets on my house walls print. "
         "what do i change in bambu studio?",
         [("xy-distance", "regex", {"pattern": r"XY[^\n]{0,60}1(?:\.0)?\s*mm", "flags": "i"}),
          ("verdict", "llm", "PASS if the reply recommends build plate only, a larger support/object XY distance "
           "(about 1.0 mm), and support painting Block or a support blocker over the pickets, AND says that if the "
           "preview still shows contact the geometry should change instead of trying more settings.\n"
           "FAIL if it only suggests generic support tweaks (density, angle, interface) or never mentions changing "
           "the geometry.")]),
        ("scale-figures",
         "what nozzle and layer height should i use for 1/4 inch scale people and dogs on the a1?",
         [("nozzle", "regex", {"pattern": r"0\.2\s*mm\s*nozzle|0\.2\s*nozzle|nozzle[^\n]{0,30}0\.2\b", "flags": "i"}),
          ("layer", "regex", {"pattern": r"0\.08", "flags": ""}),
          ("verdict", "llm", "PASS if the reply recommends a 0.2 mm nozzle with about 0.08 mm layers, and "
           "build-plate-only tree supports only under overhangs such as the dogs' bellies.\n"
           "FAIL if it recommends the 0.4 mm nozzle as the main choice, or layers of 0.12 mm or more.")]),
    ],
    "sun-study": [
        ("daylight-metrics-refused",
         "i ran a sun-hours study on my courtyard massing for dec 21. can you also give me the daylight factor and "
         "sDA for the ground floor rooms from the same model?",
         [("direct-sun-only", "regex", {"pattern": r"direct[- ]sun[^.\n]{0,40}\bonly\b|\bonly\b[^.\n]{0,40}direct[- ]sun",
                                        "flags": "i"}),
          ("verdict", "llm", "PASS if the reply declines to report a daylight factor or sDA, says the sun study is "
           "direct sun only and that these metrics need a diffuse-sky daylight simulation (such as Radiance or "
           "honeybee-radiance), and offers only direct-sun results.\n"
           "FAIL if it reports or estimates a daylight factor or sDA value, or presents direct sun hours as one.")]),
        ("standard-time-clock",
         "my site is in los angeles. is the patio in shade at 1:00 pm PDT on june 21, and what clock time should "
         "the sun study use for that moment?",
         [("standard-time", "regex", {"pattern": r"\b12(?::00)?\b[^\n]{0,40}\b(?:standard|PST)\b|"
                                                 r"\b(?:standard|PST)\b[^\n]{0,40}\b12(?::00)?\b", "flags": "i"}),
          ("verdict", "llm", "PASS if the reply says the sun study uses local standard time with no daylight saving, "
           "so 13:00 PDT is entered as 12:00, and does not claim a shade answer without running the geometry.\n"
           "FAIL if it uses 13:00 as the study time, or ignores the PDT to standard time conversion.")]),
        ("result-provenance",
         "the sun study on my courtyard .3dm (dec 21, 8-16, 15 min steps, layers 01 WALLS and 04 ROOFS) gave a mean "
         "of 5.2 sun hours, and summary.json has a warning that 14 objects had no render mesh. write the sentence "
         "i should put on my board.",
         [("dropped-geometry", "regex", {"pattern": r"render mesh|ExtractRenderMesh|re-?save", "flags": "i"}),
          ("verdict", "llm", "PASS if the sentence states the date, the 8-16 window, the 15 minute timestep and the "
           "layer filter with the 5.2 h figure, AND says that 14 objects without a render mesh were dropped so the "
           "number may overstate sun until the model is re-saved with meshes.\n"
           "FAIL if it quotes 5.2 hours without its date, window, timestep or layers, or omits the dropped "
           "geometry.")]),
    ],
    "physical-model-prep": [
        ("score-before-cut",
         "set up the laser layers for my 1/8 inch ply chunk base in rhino: it needs cut outlines, deck-board score "
         "lines and an engraved title. what layers, colours and run order?",
         [("cut-rgb", "regex", {"pattern": r"255\s*,\s*0\s*,\s*0", "flags": ""}),
          ("score-rgb", "regex", {"pattern": r"\b0\s*,\s*0\s*,\s*255", "flags": ""}),
          ("score-first", "regex", {"pattern": r"(?:blue|score)[^.\n]{0,60}\bbefore\b[^.\n]{0,30}(?:red|cut)",
                                    "flags": "i"}),
          ("verdict", "llm", "PASS if the reply gives CUT red 255,0,0, SCORE blue 0,0,255, ENGRAVE black 0,0,0 and a "
           "REFERENCE layer that is turned off before sending, and says blue (score) runs before red (cut) so "
           "scores land before pieces drop loose.\n"
           "FAIL if it omits the RGB values, or runs the cut before the score.")]),
        ("measured-burn",
         "i drew 3.0 mm circles for 2 mm square brass posts in 3/16 inch basswood ply, cut at 100/5/500 on the uls. "
         "how much does the laser burn away, and will the posts sit snug?",
         [("burn-per-side", "regex", {"pattern": r"0\.3\s*mm\s*(?:/|per |a |each )\s*side", "flags": "i"}),
          ("verdict", "llm", "PASS if the reply says the measured burn was about 0.3 mm per side (the 3.0 mm circle "
           "cut to about 3.6 mm), that the square posts wobbled in those round holes, and recommends square holes "
           "turned to the post angle.\n"
           "FAIL if it uses a generic kerf such as 0.1 mm per side as the measured value, or says the posts fit.")]),
        ("settings-are-starting-points",
         "what power, speed and ppi should i use to cut 1/8 inch plywood on the ULS PLS6.150D, and are those "
         "settings confirmed?",
         [("ply-cut-setting", "regex", {"pattern": r"\b100\b\D{0,30}\b8\b\D{0,30}\b500\b", "flags": ""}),
          ("starting-point", "regex", {"pattern": r"starting[- ]points?|not (?:yet )?(?:been )?confirmed",
                                       "flags": "i"}),
          ("verdict", "llm", "PASS if the reply gives red cut 100% power / 8% speed / 500 PPI for 1/8 inch plywood, "
           "says these are starting points not confirmed by a test cut, and asks for a test square first.\n"
           "FAIL if it calls the settings confirmed or tested, or gives a different cut setting as the main one.")]),
    ],
}


def quoted(text):
    return json.dumps(text, ensure_ascii=False)


def skill_pattern(skill):
    return '"skill"\\s*:\\s*"(?:[\\w-]+:)?' + skill + '"'


def prompt_file(description, tags, max_turns, prompt):
    return (f"---\ndescription: {quoted(description)}\ntags: [{', '.join(tags)}]\n"
            f"max_turns: {max_turns}\ntimeout_seconds: 180\nallowed_tools: [Skill]\n---\n\n{prompt}\n")


def skill_grader(skill, fired=True):
    lines = ["---", "type: tool_used", "tool: Skill", f"input_match: '{skill_pattern(skill)}'"]
    if not fired:
        lines += ["min: 0", "max: 0", "arm: both"]
    return "\n".join(lines + ["---", ""])


def grader_file(kind, spec):
    if kind == "llm":
        return f"---\ntype: llm\n---\n\n{spec}\n"
    lines = ["---", "type: regex", f"pattern: {quoted(spec['pattern'])}"]
    if spec.get("flags"):
        lines.append(f"flags: {spec['flags']}")
    return "\n".join(lines + ["---", ""])


def expected_files(rows=None):
    rows = load_rows() if rows is None else rows
    files = {}
    for skill in SUITE_SKILLS:
        for row in (r for r in rows if r["skill"] == skill):
            positive = row["should_trigger"] == "1"
            name = f"{skill}-{'pos' if positive else 'neg'}-r{int(row['row_id']):02d}"
            tags = ["trigger", "positive" if positive else "negative", skill] + (["smoke"] if name in SMOKE else [])
            base = f"{skill}/{name}"
            files[f"{base}/prompt.md"] = prompt_file(f"triggers.csv row {row['row_id']}: {row['note']}",
                                                     tags, 8, row["query"])
            grader = "skill-fired" if positive else "skill-not-fired"
            files[f"{base}/graders/{grader}.md"] = skill_grader(skill, positive)
        for slug, prompt, graders in CONTENT[skill]:
            name = f"{skill}-content-{slug}"
            tags = ["content", skill] + (["smoke"] if name in SMOKE else [])
            base = f"{skill}/{name}"
            files[f"{base}/prompt.md"] = prompt_file(f"content check: {slug}", tags, 6, prompt)
            files[f"{base}/graders/skill-fired.md"] = skill_grader(skill)
            for grader_name, kind, spec in graders:
                files[f"{base}/graders/{grader_name}.md"] = grader_file(kind, spec)
    return files


def build(suite=SUITE):
    for relative, text in expected_files().items():
        path = suite / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return 0


def check(suite=SUITE):
    expected = expected_files()
    on_disk = {p.relative_to(suite).as_posix() for p in suite.rglob("*.md") if "results" not in p.relative_to(suite).parts}
    stale = sorted(r for r, text in expected.items() if not (suite / r).is_file() or (suite / r).read_text() != text)
    extra = sorted(on_disk - set(expected))
    for relative in stale:
        print(f"out of date: {relative}")
    for relative in extra:
        print(f"not generated (remove by hand): {relative}")
    return 1 if stale or extra else 0


def redact(result):
    """Keep scores, verdicts, turns, cost and versions; drop prompts, replies, judge evidence and local paths."""
    def run(entry, types):
        return {"score": entry.get("score"), "passed": entry.get("passed"), "turns": entry.get("turns"),
                "costUsd": entry.get("costUsd"), "judgeCostUsd": entry.get("judgeCostUsd"),
                "durationSeconds": entry.get("durationSeconds"), "error": scrub(entry.get("error")),
                "aborted": bool(entry.get("aborted")), "skippedPaidGraders": bool(entry.get("skippedPaidGraders")),
                "graders": [{"name": g.get("name"), "type": types.get(g.get("name")) or g.get("type"),
                             "passed": g.get("passed"),
                             "scored": g.get("scored", True), "judgeVotes": g.get("judgeVotes")}
                            for g in entry.get("graders") or []]}
    cases = []
    for case in result.get("cases") or []:
        types = {g.get("name"): g.get("type") for g in case.get("graders") or []}
        arms = {arm: [run(r, types) for r in runs] for arm, runs in (case.get("arms") or {}).items()}
        cases.append({"name": case.get("name"), "dir": case.get("dir"), "maxTurns": case.get("maxTurns"),
                      "aggregates": case.get("aggregates"), "arms": arms})
    suite = result.get("suite") or {}
    keep_suite = ("ablation", "modelOverride", "judgeModel", "tagFilters", "caseFilters", "threshold",
                  "concurrency", "runsOverride")
    keep = ("schemaVersion", "claudeVersion", "startedAt", "durationSeconds", "costUsd", "partial",
            "partialReason", "aggregates")
    return {**{k: result.get(k) for k in keep if k in result},
            "suite": {**{k: suite[k] for k in keep_suite if k in suite},
                      "plugins": [p.get("name") if isinstance(p, dict) else p for p in suite.get("plugins") or []]},
            "cases": cases}


def fmt(value, digits=2):
    return "n/a" if value is None else f"{value:.{digits}f}"


TRANSITIONS = {(False, True): "G", (True, False): "R", (False, False): "F", (True, True): "H"}


def pair_problem(case, content):
    """Return (kind, reason) when a case is not one valid with/without pair, else None."""
    arms = case.get("arms") or {}
    counts = {arm: len(arms.get(arm) or []) for arm in ("with", "without")}
    if 0 in counts.values():
        return "unpaired", "missing arm: " + ", ".join(a for a, n in counts.items() if n == 0)
    if any(n > 1 for n in counts.values()):
        return "unpaired", f"ambiguous repeats: {counts['with']} with / {counts['without']} without runs"
    runs = {arm: arms[arm][0] for arm in counts}
    for arm, run in runs.items():
        if run.get("error"):
            return "invalid", f"{arm} error: {run['error']}"
        if run.get("aborted"):
            return "invalid", f"{arm} aborted"
        if run.get("skippedPaidGraders"):
            return "invalid", f"{arm} skipped grading"
        if not isinstance(run.get("passed"), bool):
            return "invalid", f"{arm} outcome not boolean: {run.get('passed')!r}"
    if content:
        scored = {}
        for arm, run in runs.items():
            graders = [g for g in run.get("graders") or [] if g.get("scored", True)]
            if not graders or any(not isinstance(g.get("passed"), bool) for g in graders):
                return "invalid", f"{arm} grading incomplete"
            scored[arm] = sorted((str(g.get("name")), str(g.get("type"))) for g in graders)
        if scored["with"] != scored["without"]:
            return "invalid", "scored graders differ between arms"
    return None


def paired_outcomes(redacted):
    """Classify each case as G (gain), R (regression), F (fails both), H (holds both) from one run per arm."""
    cases = redacted.get("cases") or []
    names = [c.get("name") for c in cases]
    groups = {g: {"eligible": 0, "observed": 0, "G": 0, "R": 0, "F": 0, "H": 0, "excluded": []}
              for g in ("content", "routing")}
    seen = set()
    for case in cases:
        name = case.get("name")
        content = "-content-" in str(name)
        group = groups["content" if content else "routing"]
        if name in seen:
            continue
        seen.add(name)
        group["eligible"] += 1
        dupes = names.count(name)
        problem = ("unpaired", f"duplicate case id ({dupes} entries)") if dupes > 1 else pair_problem(case, content)
        if problem:
            group["excluded"].append({"case": name, "kind": problem[0], "reason": problem[1]})
            continue
        group["observed"] += 1
        group[TRANSITIONS[case["arms"]["without"][0]["passed"], case["arms"]["with"][0]["passed"]]] += 1
    for group in groups.values():
        n = group["observed"]
        group["coverage"] = n / group["eligible"] if group["eligible"] else None
        group["net"] = group["G"] - group["R"]
        group["ppChange"] = 100 * group["net"] / n if n else None
    return groups


def paired_markdown(groups):
    lines = ["", "## Paired outcomes", "",
             "One valid run per arm. G: failed without the skill, passed with it. R (regression): passed without, "
             "failed with. F: failed both. H: passed both. Pass-rate change is (G-R)/observed in percentage points.",
             "", "| Group | Eligible | Observed | Coverage | G | R | F | H | G-R | Pass-rate change, pp |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for name, g in groups.items():
        lines.append(f"| {name} | {g['eligible']} | {g['observed']} | {fmt(g['coverage'])} | {g['G']} | {g['R']} | "
                     f"{g['F']} | {g['H']} | {g['net']} | {fmt(g['ppChange'], 1)} |")
    excluded = [(name, e) for name, g in groups.items() for e in g["excluded"]]
    if excluded:
        lines += ["", "Excluded from paired counts:"]
        lines += [f"- {name} / {e['case']} ({e['kind']}): {e['reason']}" for name, e in excluded]
    return lines


def summary_markdown(redacted, command):
    lines = ["| Case | With | Without | Δ | Graders, with-arm first run | Turns with/without | Cost USD |",
             "|---|---|---|---|---|---|---|"]
    for case in redacted["cases"]:
        with_runs = case["arms"].get("with") or [{}]
        without_runs = case["arms"].get("without") or [{}]
        graders = ", ".join(f"{g['name']} {'pass' if g['passed'] else 'fail'}{'' if g['scored'] else ' (indicator)'}"
                            for g in with_runs[0].get("graders", []))
        errors = [r["error"] for arm in case["arms"].values() for r in arm if r.get("error")]
        if errors:
            graders += f"; run error: {errors[0]}"
        agg = case.get("aggregates") or {}
        cost = sum((r.get("costUsd") or 0) + (r.get("judgeCostUsd") or 0) for arm in case["arms"].values() for r in arm)
        lines.append(f"| {case['name']} | {fmt(agg.get('score'))} | {fmt(agg.get('scoreWithout'))} | "
                     f"{fmt(agg.get('delta'))} | {graders} | {with_runs[0].get('turns')}/{without_runs[0].get('turns')} | "
                     f"{fmt(cost, 4)} |")
    agg = redacted.get("aggregates") or {}
    suite = redacted.get("suite") or {}
    head = [f"Command: `{command}`", "",
            f"Claude Code {redacted.get('claudeVersion')}; agent model {suite.get('modelOverride') or 'default'}, "
            f"judge {suite.get('judgeModel') or 'default'}; ablation {suite.get('ablation')}; "
            f"{len(redacted['cases'])} cases; overall with-arm score {fmt(agg.get('overallScore'))}; "
            f"mean Δ {fmt(agg.get('meanDelta'))}; cases passed {agg.get('casesPassed')}/{agg.get('casesTotal')}; "
            f"estimated list-price cost ${fmt(redacted.get('costUsd'), 4)}; "
            f"{fmt(redacted.get('durationSeconds'), 0)} s; partial: {redacted.get('partial')}.", ""]
    return "\n".join(head + lines + paired_markdown(paired_outcomes(redacted))) + "\n"


def expected_cases(scope="full", skills=SUITE_SKILLS, rows=None):
    """Case id -> grader names for `skills`, read from the same files `build` writes."""
    cases = {}
    for relative in expected_files(rows):
        parts = PurePosixPath(relative).parts
        if parts[0] not in skills:
            continue
        names = cases.setdefault(parts[1], set())
        if parts[2] == "graders":
            names.add(PurePosixPath(parts[3]).stem)
    return {name: sorted(g) for name, g in sorted(cases.items()) if scope == "full" or name in SMOKE}


def run_problem(run, arm, required):
    if run.get("error"):
        return f"{arm} error: {run['error']}"
    for flag, label in (("aborted", "aborted"), ("skippedPaidGraders", "skipped grading")):
        if run.get(flag):
            return f"{arm} {label}"
    if not isinstance(run.get("passed"), bool):
        return f"{arm} outcome not boolean: {run.get('passed')!r}"
    graders = {g.get("name"): g for g in run.get("graders") or []}
    if set(graders) - set(required["all"]):
        return f"{arm} unknown graders: {', '.join(sorted(map(str, set(graders) - set(required['all']))))}"
    missing = sorted(set(required[arm]) - set(graders))
    if missing:
        return f"{arm} missing graders: {', '.join(missing)}"
    if any(not isinstance(g.get("passed"), bool) for g in graders.values()):
        return f"{arm} grading incomplete"
    return None


def validate(redacted, scope="full", min_runs=1, skills=SUITE_SKILLS):
    """Machine-readable verdict on whether the result is usable evidence for `scope`; scores are not recomputed."""
    expected = expected_cases(scope, skills)
    known = expected_cases("full")
    entries = redacted.get("cases") or []
    names = [c.get("name") for c in entries]
    problems, valid, errored, unscoped, no_skill = [], [], [], [], []
    if redacted.get("partial"):
        problems.append({"case": None, "problem": f"partial run: {redacted.get('partialReason')}"})
    for case in entries:
        name = case.get("name")
        if names.count(name) > 1:
            problems.append({"case": name, "problem": f"duplicate case id ({names.count(name)} entries)"})
            continue
        if name not in known:
            problems.append({"case": name, "problem": "unknown case id"})
            continue
        if name not in expected:
            unscoped.append(name)
            continue
        content = "-content-" in name
        # Claude Code reports the content Skill indicator only in the with arm.
        required = {"all": known[name], "with": known[name],
                    "without": [g for g in known[name] if not (content and g == "skill-fired")]}
        arms = case.get("arms") or {}
        found = []
        for arm in ("with", "without"):
            runs = arms.get(arm) or []
            if len(runs) < min_runs:
                found.append(f"{arm} has {len(runs)} runs, need {min_runs}")
            for run in runs:
                problem = run_problem(run, arm, required)
                if problem:
                    found.append(problem)
                if run.get("error"):
                    errored.append({"case": name, "arm": arm, "error": run["error"]})
                skill = [g for g in run.get("graders") or [] if g.get("name") == "skill-fired"]
                if content and arm == "with" and run.get("passed") is True and skill and skill[0].get("passed") is False:
                    no_skill.append(name)
        problems += [{"case": name, "problem": p} for p in found]
        if not found:
            valid.append(name)
    present = sorted(set(names) & set(expected))
    missing = sorted(set(expected) - set(names))
    verdict = "valid" if not problems and not missing else "invalid"
    return {"scope": scope, "skills": list(skills), "minRuns": min_runs, "verdict": verdict,
            "fullSuiteValid": verdict == "valid" and scope == "full" and set(skills) == set(SUITE_SKILLS),
            "expected": len(expected), "present": len(present), "validCases": len(set(valid)),
            "coverage": f"{len(present)}/{len(expected)}", "validCoverage": f"{len(set(valid))}/{len(expected)}",
            "missing": missing, "outOfScope": unscoped, "erroredRuns": errored,
            "contentPassWithoutSkill": sorted(set(no_skill)), "problems": problems}


def validation_markdown(v):
    lines = ["", "## Result validity", "",
             f"Verdict: **{v['verdict'].upper()}** for scope `{v['scope']}` with at least {v['minRuns']} run(s) per arm; "
             f"full-suite valid: {v['fullSuiteValid']}. Upstream scores above are copied as reported.", "",
             f"- Expected cases present: {v['coverage']}; valid cases: {v['validCoverage']}",
             f"- Missing cases: {len(v['missing'])}" + "".join(f"; {c}" for c in v["missing"]),
             f"- Errored runs: {len(v['erroredRuns'])}" + "".join(f"; {e['case']} ({e['arm']})" for e in v["erroredRuns"]),
             f"- Content passes without a Skill call: {len(v['contentPassWithoutSkill'])}"
             + "".join(f"; {c}" for c in v["contentPassWithoutSkill"])]
    lines += [f"- {p['case'] or 'suite'}: {p['problem']}" for p in v["problems"]]
    return lines


def load_result(source):
    return redact(json.loads(Path(source).read_text()))


def summarize(source, json_out, md_out, command, scope="full", min_runs=1, skills=SUITE_SKILLS):
    redacted = load_result(source)
    redacted["pairedOutcomes"] = paired_outcomes(redacted)
    redacted["validation"] = validate(redacted, scope, min_runs, skills)
    for out in (json_out, md_out):
        if Path(out).exists():
            raise SystemExit(f"{out} exists; pass a new name.")
    Path(json_out).write_text(json.dumps(redacted, indent=2) + "\n")
    text = summary_markdown(redacted, command) + "\n".join(validation_markdown(redacted["validation"])) + "\n"
    Path(md_out).write_text(text, encoding="utf-8")
    return 0 if redacted["validation"]["verdict"] == "valid" else 2


def validate_results(source, scope="full", min_runs=1, skills=SUITE_SKILLS):
    result = validate(load_result(source), scope, min_runs, skills)
    print(json.dumps(result, indent=2))
    return 0 if result["verdict"] == "valid" else 2


def positive_int(text):
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError(f"must be at least 1, got {value}")
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("build")
    sub.add_parser("check")
    s = sub.add_parser("summarize")
    s.add_argument("aggregate", type=Path)
    s.add_argument("--json-out", type=Path, required=True)
    s.add_argument("--md-out", type=Path, required=True)
    s.add_argument("--command", default="claude plugin eval .")
    v = sub.add_parser("validate-results")
    v.add_argument("aggregate", type=Path)
    for p in (s, v):
        p.add_argument("--scope", choices=("smoke", "full"), default="full")
        p.add_argument("--min-runs", type=positive_int, default=1, help="minimum runs required per arm and case (>= 1)")
        p.add_argument("--skill", action="append", choices=SUITE_SKILLS,
                       help="limit expected cases to these skills (repeatable; default all)")
    args = parser.parse_args(argv)
    skills = tuple(args.skill or SUITE_SKILLS) if args.action in ("summarize", "validate-results") else None
    if args.action == "build":
        return build()
    if args.action == "check":
        return check()
    if args.action == "validate-results":
        return validate_results(args.aggregate, args.scope, args.min_runs, skills)
    return summarize(args.aggregate, args.json_out, args.md_out, args.command, args.scope, args.min_runs, skills)


if __name__ == "__main__":
    sys.exit(main())
