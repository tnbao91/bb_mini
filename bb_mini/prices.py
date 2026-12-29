"""Read the providers' official price pages and estimate what a run would cost at API rates."""

from datetime import datetime, timezone
import html
import json
from math import isfinite
import re
import subprocess
import sys

TOKEN_KEYS = ("input_tokens", "cache_read_tokens", "cache_write_tokens", "output_tokens")
OPENAI_COLUMNS = ("input", "cached input", "30m write", "output")
CLAUDE_COLUMNS = ("Model", "Base input tokens", "5m cache writes", "1h cache writes", "Cache hits and refreshes", "Output tokens")
DATED = re.compile(r"(through|starting) ([A-Z][a-z]+ \d{1,2}, \d{4})")
TIER = re.compile(r"prompts (<=|>) (\d+)k(?: tokens)?")
SNAPSHOT = re.compile(r"-(\d{4}-\d{2}-\d{2}|\d{8})$")


def mapping(value):
    return value if isinstance(value, dict) else {}


def amount(value):
    return value if type(value) in (int, float) and isfinite(value) and value >= 0 else None


def dollars(cell):
    match = re.fullmatch(r"\$(\d+(?:\.\d+)?)(?: / MTok)?", cell.strip())
    return float(match[1]) if match else None


def rates(values):
    """Name the four rates, or return None when the page leaves one unclear."""
    if None in values or values[1] > values[0]:
        return None
    return dict(zip(TOKEN_KEYS, values))


def table_rows(lines):
    """Yield (header, cells) for each row of the Markdown tables in these lines."""
    header = None
    for line in lines:
        if not line.startswith("|"):
            header = None
            continue
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")]
        if header is None:
            header = cells
        elif not all(re.fullmatch(r":?-+:?", cell) for cell in cells) and len(cells) == len(header):
            yield header, cells


def openai_tier(row, prefix):
    values = [dollars(row.get(prefix + name, "")) for name in OPENAI_COLUMNS]
    if row.get(prefix + "30m write", "-") == "-":
        values[2] = values[0]  # No separate price: cache writes cost the same as input.
    return rates(values)


def openai_prices(page):
    section = page.partition("### Standard pricing data")[2].partition("###")[0]
    threshold = re.search(r"requests with up to ([\d,]+) input tokens", page)
    models = {}
    for header, cells in table_rows(section.splitlines()):
        row = {name.lower(): cell for name, cell in zip(header, cells)}
        price = openai_tier(row, "short context ") or openai_tier(row, "")
        if price is None:
            continue
        if row.get("long context input", "-") != "-":
            long = openai_tier(row, "long context ")
            if long is None or threshold is None:
                continue
            price["long_context"] = {"above": int(threshold[1].replace(",", "")), **long}
        models[row["model"].partition(" (")[0]] = price
    return models


def claude_prices(page):
    models = {}
    for header, cells in table_rows(page.splitlines()):
        name = re.match(r"Claude ([A-Z][a-z]+) (\d+(?:\.\d+)?)(?: \((.*)\))?", cells[0])
        if tuple(header) != CLAUDE_COLUMNS or not name:
            continue
        base, short, _, read, output = (dollars(re.sub(r"<sup>.*?</sup>", "", cell)) for cell in cells[1:])
        price = rates((base, read, short, output))
        if price is None:
            continue
        model = f"claude-{name[1].lower()}-{name[2].replace('.', '-')}"
        limit = re.match(r"for prompts (up to|over) ([\d,]+) tokens", name[3] or "")
        if limit and limit[1] == "over":
            if model in models:
                models[model]["long_context"] = {"above": int(limit[2].replace(",", "")), **price}
        else:
            models[model] = price
    return models


def google_cell(cell):
    """Split a cell into {(tier, start date): price}. Return None for anything not understood."""
    found = {}
    for value, note in re.findall(r"\$(\d+(?:\.\d+)?)([^$]*)", cell):
        if "per hour" in note or "(audio)" in note:
            continue  # Cache storage and audio input do not apply to coding runs.
        dated, tier = DATED.search(note), TIER.search(note)
        start = datetime.strptime(dated[2], "%B %d, %Y").date().isoformat() if dated and dated[1] == "starting" else None
        above = int(tier[2]) * 1000 if tier and tier[1] == ">" else None
        rest = re.sub(r"\([^)]*\)|Implicit caching only|[\s.,*\\]", "", TIER.sub("", DATED.sub("", note)))
        if rest or (above, start) in found:
            return None
        found[above, start] = float(value)
    return found


def google_prices(page):
    models = {}
    for section in re.split(r"\n## ", page)[1:]:
        intro, _, standard = section.partition("\nStandard\n")
        table = re.match(r"\s*<table>(.*?)</table>", standard, re.S)
        names = re.findall(r"^\*\[`(gemini-[^`]+)`\]", intro, re.M)
        if not table or not names:
            continue
        cells = {}
        for row in re.findall(r"<tr>(.*?)</tr>", table[1], re.S):
            columns = [" ".join(html.unescape(re.sub(r"</?[a-z][^>]*>", " ", cell)).split())
                       for cell in re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", row, re.S)]
            if columns:
                cells[columns[0].partition(" price")[0]] = google_cell(columns[-1])
        parts = [cells.get(key) for key in ("Input", "Context caching", "Output")]
        if not all(parts) or any(part.keys() != parts[0].keys() for part in parts) or (None, None) not in parts[0]:
            continue
        # Gemini does not bill cache writes separately from input.
        tiers = {key: rates([parts[0][key], parts[1][key], parts[0][key], parts[2][key]]) for key in parts[0]}
        if None in tiers.values() or any(above and start for above, start in tiers):
            continue
        price = tiers.pop((None, None))
        for (above, start), tier in tiers.items():
            if above:
                price["long_context"] = {"above": above, **tier}
            else:
                price.setdefault("changes", []).append({"from": start, **tier})
        models.update((name, price) for name in names)
    return models


PAGES = {
    "claude-code": ("Anthropic", "https://platform.claude.com/docs/en/about-claude/pricing.md", claude_prices),
    "codex": ("OpenAI", "https://developers.openai.com/api/docs/pricing.md", openai_prices),
    "antigravity": ("Google", "https://ai.google.dev/gemini-api/docs/pricing.md.txt", google_prices),
}


def fetch_prices(provider):
    name, url, parse = PAGES[provider]
    result = subprocess.run(["curl", "-fsSL", "--proto", "=https", "--proto-redir", "=https", "--max-time", "25",
                             "--max-filesize", "5000000", url],
                            capture_output=True, text=True, encoding="utf-8", timeout=30, check=False)
    if result.returncode:
        raise RuntimeError(f"could not download {url}: curl exited with status {result.returncode}")
    models = parse(result.stdout.replace("\r\n", "\n"))
    if not models:
        raise RuntimeError(f"no prices recognized on {url}; the page layout may have changed")
    return {"name": name, "source": url, "updated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "unit": "USD per million tokens", "models": models}


def read_json(path):
    try:
        return mapping(json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        print(f"Worker telemetry: could not read {path.name}", file=sys.stderr)
        return {}


class Prices:
    """Prices set by the user in telemetry-prices.json, then the official ones saved by `bb models`."""

    def __init__(self, root):
        self.manual = read_json(root / "telemetry-prices.json")
        self.official = mapping(read_json(root / "provider_models.json").get("prices"))

    def find(self, cli, model, effort, started):
        manual = mapping(self.manual.get(cli))
        price = manual.get(model) or manual.get(f"{model}-{effort}")
        if price or not isinstance(model, str):
            return mapping(price)
        day = datetime.fromtimestamp(started, timezone.utc).date().isoformat()
        for page in map(mapping, self.official.values()):
            models = mapping(page.get("models"))
            price = mapping(models.get(model) or models.get(SNAPSHOT.sub("", model)))
            if not price:
                continue
            fetched = str(page.get("updated_at"))[:10]
            for change in price.get("changes", []):
                if change["from"] <= day:
                    price = change
            later = " · priced after the run" if fetched > day else ""
            return {**price, "basis": f"{page.get('name')} standard API prices, fetched {fetched}{later}"}
        return {}

    def estimate(self, run, usage, requests=None):
        """Estimate a run. Requests, when they add up to the usage, decide which ones pay long-context rates."""
        model = run.get("model")
        price = self.find(run.get("cli"), model, run.get("effort"), run["started"])
        basis, long = price.get("basis"), mapping(price.get("long_context"))
        if not isinstance(basis, str) or not basis.strip() or "input_tokens" not in usage or "output_tokens" not in usage:
            return {}
        if str(model).startswith("claude-") and usage.get("cache_write_tokens") and " API prices" in basis:
            basis += " · may be low: one-hour cache writes cost more"
        above, large = amount(long.get("above")), {}
        if above is not None and usage["input_tokens"] > above:
            if requests is None:
                basis += " · may be low: requests over the long-context limit cost more"
            else:
                rows = [row for row in requests if (row.get("input_tokens") or 0) > above]
                large = {key: sum(row.get(key) or 0 for row in rows) for key in TOKEN_KEYS if key in usage}
        costs = [charge({key: usage[key] - large.get(key, 0) for key in TOKEN_KEYS if key in usage}, price)]
        if any(large.values()):
            costs.append(charge(large, long))
        if None in costs:
            return {}
        return {"estimated_cost_usd": round(sum(costs), 9), "estimate_basis": basis.strip()[:240]}


def charge(usage, price):
    values = [amount(price.get(key)) for key in TOKEN_KEYS]
    if None in values:
        return None
    full, read_rate, write_rate, _ = values
    read, write = usage.get("cache_read_tokens"), usage.get("cache_write_tokens")
    if (read is None and read_rate != full) or (write is None and write_rate != full):
        return None
    read, write = read or 0, write or 0
    ordinary = usage["input_tokens"] - read - write
    if ordinary < 0 or usage["output_tokens"] < 0:
        return None
    return sum(tokens * rate for tokens, rate in zip((ordinary, read, write, usage["output_tokens"]), values)) / 1_000_000
