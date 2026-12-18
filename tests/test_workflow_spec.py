"""Unit tests for workflow spec: Jinja2 sandbox, stable step IDs, handoffs, and routing."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from jinja2.exceptions import SecurityError

from vigil.workflow_spec import (
    build_decision_questions_payload,
    build_handoff_repair_prompt,
    build_template_context,
    evaluate_route_condition,
    extract_decision_vars,
    map_fields,
    match_route,
    normalize_decisions,
    normalize_outputs,
    normalize_routes,
    normalize_runner,
    normalize_steps,
    render_handoff_contract,
    render_jinja_template,
    resolve_route_target,
    validate_handoff_file,
)


class OutputsAndHandoffTest(unittest.TestCase):
    def test_normalize_outputs_and_validation_cases(self) -> None:
        outputs = normalize_outputs(
            {
                "verdict": {
                    "type": "enum",
                    "values": ["real_issue", "llm_fluff"],
                    "description": "Overall verdict",
                },
                "evidence": {"type": "text", "description": "Concrete proof"},
                "optional_tag": {"type": "text", "required": False, "default": "none"},
            }
        )
        self.assertEqual(outputs["verdict"]["values"], ["real_issue", "llm_fluff"])

        with self.assertRaises(ValueError):
            normalize_outputs({"1bad": {"type": "text"}})
        with self.assertRaises(ValueError):
            normalize_outputs({"v": {"type": "enum", "values": []}})

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "handoff.json"
            self.assertIn("does not exist", validate_handoff_file(p, outputs)[1] or "")

            p.write_text("", encoding="utf-8")
            self.assertIn("empty", validate_handoff_file(p, outputs)[1] or "")

            p.write_text("{bad json", encoding="utf-8")
            self.assertIn("invalid JSON", validate_handoff_file(p, outputs)[1] or "")

            p.write_text('["array"]', encoding="utf-8")
            self.assertIn("expected JSON object", validate_handoff_file(p, outputs)[1] or "")

            p.write_text(json.dumps({"verdict": "maybe", "evidence": "ok"}), encoding="utf-8")
            _, err = validate_handoff_file(p, outputs)
            assert err is not None
            self.assertIn("not in allowed values", err)

            repair = build_handoff_repair_prompt(p, err, outputs)
            self.assertIn(str(p), repair)
            self.assertIn('["real_issue", "llm_fluff"]', repair)

            p.write_text(
                json.dumps({"verdict": "real_issue", "evidence": "src/auth.py#L40"}),
                encoding="utf-8",
            )
            extracted, ok_err = validate_handoff_file(p, outputs)
            self.assertIsNone(ok_err)
            self.assertEqual(
                extracted,
                {"verdict": "real_issue", "evidence": "src/auth.py#L40", "optional_tag": "none"},
            )

            contract = render_handoff_contract(p, outputs)
            self.assertIn("<handoff_contract>", contract)


class JinjaSandboxAndStableIdsTest(unittest.TestCase):
    def test_conditional_templates_stable_step_id_and_untrusted_isolation(self) -> None:
        ctx = build_template_context(
            event_data={
                "title": "PM Question",
                "url": "https://example.test/1",
                "source": "ado",
                "author": "pm",
            },
            event_context="Untrusted: {{ 7 * 7 }} {% if true %}RAW{% endif %}",
            prev_output="Verified line 12",
            step_outputs="Step 1 output",
            steps_data=[
                {
                    "id": "s_verify",
                    "index": 1,
                    "name": "Verify",
                    "status": "done",
                    "output": "Checked auth.py",
                    "vars": {"verdict": "REAL_ISSUE", "evidence": "Line 42"},
                },
                {
                    "id": "s_critique",
                    "index": 2,
                    "name": "Critique",
                    "status": "pending",
                    "output": "",
                    "vars": {},
                },
            ],
            run_vars={"verdict": "REAL_ISSUE", "evidence": "Line 42"},
            steering="Keep under 3 lines",
            result_file="/tmp/step-2.json",
            total_turns=2,
            max_turns=10,
        )

        tpl = (
            "{% if vars.verdict | lower == 'real_issue' %}"
            "By ID: {{ step.s_verify.vars.evidence }} / By Pos: {{ step.1.vars.verdict }}\n"
            "{% endif %}"
            "Context: {{ event.context }}\n"
            "Steering: {{ steering }}"
        )
        rendered = render_jinja_template(tpl, ctx)
        self.assertIn("By ID: Line 42 / By Pos: REAL_ISSUE", rendered)
        self.assertIn("{{ 7 * 7 }} {% if true %}RAW{% endif %}", rendered)
        self.assertIn("Steering: Keep under 3 lines", rendered)

    def test_route_conditions_sandbox_and_stable_id_resolution(self) -> None:
        routes = normalize_routes(
            [
                {"when": "verdict == 'llm_fluff'", "action": "exit", "event_status": "ignored"},
                {"when": "verdict == 'chain'", "action": "pipeline", "target": "other_flow"},
                {
                    "when": "verdict == 'real_issue' and total_turns < max_turns",
                    "action": "goto",
                    "target": "s_verify",
                    "feedback": "Fix {{ vars.verdict }}",
                },
            ]
        )
        # Legacy action 'pipeline' normalizes to canonical 'workflow'.
        self.assertEqual(routes[1]["action"], "workflow")

        with self.assertRaises(ValueError):
            normalize_routes([{"when": "invalid ==", "action": "exit"}])

        ctx = build_template_context(
            event_data={},
            event_context="",
            prev_output="",
            step_outputs="",
            steps_data=[
                {
                    "id": "s_verify",
                    "index": 1,
                    "name": "Verify",
                    "status": "done",
                    "output": "",
                    "vars": {},
                }
            ],
            run_vars={"verdict": "real_issue"},
            total_turns=1,
            max_turns=5,
        )
        matched = match_route(routes, ctx)
        assert matched is not None
        self.assertEqual(matched["action"], "goto")

        steps = [
            {"id": "s_verify", "name": "Renamed Verify"},
            {"id": "s_draft", "name": "Draft"},
        ]
        # Resolves stable ID even after step was renamed!
        self.assertEqual(resolve_route_target("s_verify", steps), 0)
        self.assertEqual(resolve_route_target("2", steps), 1)
        self.assertEqual(resolve_route_target("draft", steps), 1)

        with self.assertRaises(SecurityError):
            render_jinja_template("{{ ''.__class__.__mro__[1].__subclasses__() }}", {})
        with self.assertRaises(SecurityError):
            evaluate_route_condition("''.__class__.__mro__[1].__subclasses__()", {})


class DecisionsAndMappingsTest(unittest.TestCase):
    def test_canonical_runners_decisions_and_field_mapping_wildcard(self) -> None:
        self.assertEqual(normalize_runner(None), "agent")
        self.assertEqual(normalize_runner("conclave"), "agent")
        self.assertEqual(normalize_runner("gemini_decision"), "decision")
        self.assertEqual(normalize_runner("condition"), "condition")
        self.assertEqual(normalize_runner("wait"), "wait")
        with self.assertRaises(ValueError):
            normalize_runner("invalid_runner")

        steps = normalize_steps(
            [
                {
                    "name": "Check",
                    "runner": "decision",
                    "settings": {"profile": "gemini_1"},
                    "decisions": {"ok": {"type": "noul", "instructions": "Proceed?"}},
                },
                {"name": "Fix", "runner": "conclave", "harness": "codex"},
            ]
        )
        self.assertEqual(steps[0]["runner"], "decision")
        self.assertEqual(steps[1]["runner"], "agent")
        self.assertTrue(steps[0]["id"])
        self.assertNotEqual(steps[0]["id"], steps[1]["id"])

        decisions = normalize_decisions(
            {
                "should_promote": {
                    "type": "noul",
                    "threshold": 0.65,
                    "instructions": "Needs action?",
                    "true_description": "Yes",
                    "false_description": "No",
                },
                "category": {
                    "type": "choice",
                    "instructions": "Pick category",
                    "criteria": {"bug": "Bug report", "chat": "Casual"},
                },
                "urgency": {
                    "type": "score",
                    "instructions": "How urgent?",
                    "criteria": ["Low", "Normal", "High"],
                },
            }
        )
        payload = build_decision_questions_payload(decisions)
        self.assertEqual(payload["should_promote"]["criteria"]["true_description"], "Yes")

        vars_out, summary = extract_decision_vars(
            decisions,
            {
                "should_promote": {"noul": 0.82},
                "category": {"choice": "bug", "confidence": 0.9},
                "urgency": {"score": 2, "normalized": 1.0},
            },
        )
        self.assertEqual(vars_out["should_promote"], "true")
        self.assertEqual(vars_out["category"], "bug")
        self.assertEqual(vars_out["urgency"], "2.0000")
        self.assertIn("should_promote=true", summary)

        mapped = map_fields(
            {
                "fields": {
                    "body": {"github": "{{ event.payload.body }}", "*": "{{ event.title }}"},
                }
            },
            {"event": {"source": "slack", "title": "Fallback title", "payload": {}}},
        )
        self.assertEqual(mapped, {"body": "Fallback title"})


if __name__ == "__main__":
    unittest.main()
