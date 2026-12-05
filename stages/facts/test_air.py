"""Regression tests for the AIR Responses envelope used by Facts."""

import json
from unittest import TestCase

from stages.facts import build_facts, parse_air_response


class AirResponseTests(TestCase):
    def test_completed_with_reasoning_and_output_text(self):
        source = "內文"
        quote = "報名截止：12 月 9 日。"
        document = {
            "pages": [{"source": source, "page": 0, "text": quote}],
            "attachments": [],
        }
        candidates = {
            "facts": [{"type": "deadline", "source": source, "page": 0,
                       "text": "報名截止:１２月９日。"}],
            "missing": ["documents"],
        }
        response = {
            "status": "completed",
            "incomplete_details": None,
            "error": None,
            "usage": {"output_tokens": 693},
            "output": [
                {"type": "reasoning", "content": []},
                {"type": "message", "status": "completed", "content": [
                    {"type": "output_text", "text": json.dumps(candidates)},
                ]},
            ],
        }
        parsed, usage = parse_air_response(response)
        result, _ = build_facts(parsed, document, "https://example.org/notice")
        self.assertEqual(usage, {"output_tokens": 693})
        self.assertEqual(result["facts"][0]["text"], quote)
        self.assertTrue(result["facts"][0]["verified"])
        self.assertEqual(result["facts"][0]["origin"], "ai")
        self.assertEqual(result["missing"], ["documents"])

    def test_failed_http_success_envelope_with_empty_output(self):
        response = {
            "status": "failed", "incomplete_details": None,
            "usage": None, "output": [],
        }
        with self.assertRaisesRegex(ValueError, "status=failed"):
            parse_air_response(response)

    def test_incomplete_output_is_never_parsed_as_success(self):
        response = {
            "status": "incomplete",
            "incomplete_details": {"reason": "max_output_tokens"},
            "output": [{"type": "message", "content": [
                {"type": "output_text", "text": '{"facts":[],"missing":[]}'},
            ]}],
        }
        with self.assertRaisesRegex(ValueError, "max_output_tokens"):
            parse_air_response(response)

    def test_invalid_json_is_distinct_from_failed_status(self):
        response = {"status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": '{"facts":'}]},
        ]}
        with self.assertRaisesRegex(ValueError, "JSON"):
            parse_air_response(response)

    def test_completed_without_message_is_rejected(self):
        response = {"status": "completed", "output": [
            {"type": "reasoning", "content": []},
        ]}
        with self.assertRaisesRegex(ValueError, "沒有回傳文字"):
            parse_air_response(response)
