from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from bb_mini.prices import Prices, claude_prices, fetch_prices, google_prices, openai_prices

OPENAI = """For models with **Long** rates, use **Short** for requests with up to 272,000 input tokens.
### Standard pricing data

| Model | Short context input | Short context output | Short context cached input | Short context 30m write | Short context 12h write | Long context input | Long context output | Long context cached input | Long context 30m write | Long context 12h write |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| gpt-a | $1.00 | $5.00 | $0.10 | $1.25 | $2.50 | $2.00 | $7.50 | $0.20 | $2.50 | $5.00 |
| gpt-b (<272K context length) | $2.00 | $8.00 | $0.50 | - | - | - | - | - | - | - |
| gpt-uncached | $2.00 | $8.00 | - | - | - | - | - | - | - | - |

### Batch pricing data

| Model | Input | Output | Cached input |
| --- | --- | --- | --- |
| gpt-a | $0.50 | $2.50 | $0.05 |
"""
CLAUDE = """| Model | Base input tokens | 5m cache writes | 1h cache writes | Cache hits and refreshes | Output tokens |
| :---- | :---- | :---- | :---- | :---- | :---- |
| Claude Opus 5.6 | $4 / MTok | $5 / MTok | $8 / MTok | $0.20 / MTok<sup>2</sup> | $20 / MTok |
| Claude Haiku 5.5 (for prompts up to 100,000 tokens) | $0.10 / MTok | $0.125 / MTok | $0.20 / MTok | $0.01 / MTok | $0.50 / MTok |
| Claude Haiku 5.5 (for prompts over 100,000 tokens) | $0.50 / MTok | $0.625 / MTok | $1 / MTok | $0.05 / MTok | $2.50 / MTok |

| Model | Batch input | Batch output |
| :---- | :---- | :---- |
| Claude Opus 5.6 | $2 / MTok | $10 / MTok |
"""


def google_section(model, given, cached, output):
    rows = "".join(f"<tr>\n<td>\n{label}\n</td>\n<td>\nNot available\n</td>\n<td>\n{cell}\n</td>\n</tr>\n"
                   for label, cell in (("Input price", given), ("Output price (including thinking tokens)", output), ("Context caching price", cached)))
    return f"\n## Name {{#{model}}}\n\n*[`{model}`](/docs/{model})*\n\nStandard\n\n<table>\n{rows}</table>\n\nBatch\n\n<table></table>\n"


def seconds(day):
    return datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp()


class PriceTests(unittest.TestCase):
    def test_openai_uses_only_the_standard_table(self):
        models = openai_prices(OPENAI)
        self.assertEqual(set(models), {"gpt-a", "gpt-b"})
        self.assertEqual((models["gpt-a"]["input_tokens"], models["gpt-a"]["cache_write_tokens"]), (1, 1.25))
        self.assertEqual((models["gpt-a"]["long_context"]["above"], models["gpt-a"]["long_context"]["output_tokens"]), (272000, 7.5))
        self.assertEqual(models["gpt-b"]["cache_write_tokens"], 2)

    def test_claude_reads_versions_footnotes_and_long_prompts(self):
        models = claude_prices(CLAUDE)
        self.assertEqual(models["claude-opus-5-6"], {"input_tokens": 4, "cache_read_tokens": .2, "cache_write_tokens": 5, "output_tokens": 20})
        self.assertEqual((models["claude-haiku-5-5"]["input_tokens"], models["claude-haiku-5-5"]["long_context"]["above"]), (.1, 100000))

    def test_google_reads_tiers_and_announced_changes_and_skips_unclear_cells(self):
        dated = "${} through December 31, 2026.<br /> ${} starting January 1, 2027."
        page = (google_section("gemini-flat", "$3.00", "$0.15   <br />Implicit caching only (explicit caching is not supported).", "$15.00")
                + google_section("gemini-dated", dated.format("0.75", "1.50"),
                                 dated.format("0.075", "0.15") + " $0.50 / 1,000,000 tokens per hour (storage price) through December 31, 2026.",
                                 dated.format("3.75", "7.50"))
                + google_section("gemini-tiered", *(f"${a}, prompts <= 200k tokens<br /> ${b}, prompts > 200k tokens" for a, b in ((2, 4), (.2, .4), (12, 18))))
                + google_section("gemini-unclear", "$3.00 or $0.01/min", "$0.15", "$15.00"))
        models = google_prices(page)
        self.assertEqual(set(models), {"gemini-flat", "gemini-dated", "gemini-tiered"})
        self.assertEqual(models["gemini-dated"]["changes"][0]["from"], "2027-01-01")
        self.assertEqual(models["gemini-tiered"]["long_context"]["above"], 200000)

    def test_changed_layout_is_reported(self):
        with patch("bb_mini.prices.subprocess.run") as run:
            run.return_value.returncode, run.return_value.stdout = 0, OPENAI.replace("Short context input", "Input rate").replace("| Input |", "| In |")
            with self.assertRaisesRegex(RuntimeError, "layout may have changed"):
                fetch_prices("codex")

    def estimate(self, usage, *, model="gpt-a", day="2026-12-30", manual=None, requests=None, cli="codex"):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pages = {"codex": openai_prices(OPENAI), "claude-code": claude_prices(CLAUDE), "antigravity": google_prices(google_section(
                "gemini-dated", *("${} through December 31, 2026. ${} starting January 1, 2027.".format(*pair) for pair in ((1, 2), (.1, .2), (4, 8)))))}
            (root / "provider_models.json").write_text(json.dumps({"providers": {}, "prices": {
                key: {"name": key, "updated_at": "2026-12-29T00:00:00+00:00", "models": models} for key, models in pages.items()}}))
            if manual:
                (root / "telemetry-prices.json").write_text(json.dumps(manual))
            return Prices(root).estimate({"cli": cli, "model": model, "effort": "low", "started": seconds(day)}, usage, requests)

    def test_estimate_uses_official_prices_and_names_their_source(self):
        usage = {"input_tokens": 100000, "cache_read_tokens": 80000, "cache_write_tokens": 0, "output_tokens": 1000}
        result = self.estimate(usage)
        self.assertAlmostEqual(result["estimated_cost_usd"], .033)
        self.assertEqual(result["estimate_basis"], "codex standard API prices, fetched 2026-12-29")
        self.assertIn("priced after the run", self.estimate(usage, day="2026-12-01")["estimate_basis"])
        self.assertEqual(self.estimate(usage, model="gpt-unknown"), {})
        self.assertEqual(self.estimate({"input_tokens": 100, "output_tokens": 1}), {})

    def test_user_prices_come_first(self):
        manual = {"codex": {"gpt-a-low": {"input_tokens": 10, "cache_read_tokens": 10, "cache_write_tokens": 10, "output_tokens": 0, "basis": "Contract"}}}
        self.assertEqual(self.estimate({"input_tokens": 100000, "output_tokens": 5}, manual=manual),
                         {"estimated_cost_usd": 1, "estimate_basis": "Contract"})

    def test_only_requests_over_the_limit_pay_long_context_rates(self):
        usage = {"input_tokens": 500000, "cache_read_tokens": 0, "cache_write_tokens": 0, "output_tokens": 2000}
        small = [{**usage, "input_tokens": 250000, "output_tokens": 1000}] * 2
        large = [{**usage, "input_tokens": 200000, "output_tokens": 1000}, {**usage, "input_tokens": 300000, "output_tokens": 1000}]
        self.assertAlmostEqual(self.estimate(usage, requests=small)["estimated_cost_usd"], .51)
        self.assertAlmostEqual(self.estimate(usage, requests=large)["estimated_cost_usd"], .2 + .005 + .6 + .0075)
        self.assertIn("may be low", self.estimate(usage)["estimate_basis"])

    def test_announced_change_applies_from_its_date(self):
        usage = {"input_tokens": 1000000, "cache_read_tokens": 0, "output_tokens": 0}
        for day, expected in (("2026-12-31", 1), ("2027-01-01", 2)):
            self.assertEqual(self.estimate(usage, model="gemini-dated", day=day, cli="agy")["estimated_cost_usd"], expected)


if __name__ == "__main__":
    unittest.main()
