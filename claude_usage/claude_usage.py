import hashlib
import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from pricing_cache import PricingCache


class ClaudeUsage:
    DEFAULT_CLAUDE_DIR = Path("~/.claude/projects").expanduser()

    # Wh / L per token, derived from the "Median Claude Code session" data
    # point (~500k input + ~90k output tokens -> ~41 Wh, ~0.082 L). Applied
    # uniformly to input + output tokens; cache tokens aren't factored in
    # since the source data doesn't break those out.
    WH_PER_TOKEN = 41 / (500_000 + 90_000)
    L_PER_TOKEN = 0.082 / (500_000 + 90_000)

    def __init__(self, claude_dir=None):
        self.claude_dir = self.DEFAULT_CLAUDE_DIR if claude_dir is None else Path(claude_dir).expanduser()
        self.pricing_cache = PricingCache()

    def load_pricing(self, force_refresh: bool = False):
        self.pricing_cache.load_pricing(force_refresh=force_refresh)

    @staticmethod
    def _record_key(entry: dict, line: str) -> str:
        """A stable dedup key. Claude Code sometimes writes the same message
        into more than one file, so we key on message id + requestId when
        present, and fall back to a hash of the line."""
        msg = entry.get("message", {}) or {}
        msg_id = msg.get("id")
        request_id = entry.get("requestId")
        if msg_id or request_id:
            return f"{msg_id}:{request_id}"
        return hashlib.sha256(line.encode("utf-8")).hexdigest()

    def iter_usage_records(self):
        """Yield dicts: {timestamp (datetime), model, input_tokens, output_tokens,
        cache_creation_tokens, cache_read_tokens} for every assistant message
        with usage data, deduped across files."""
        files = sorted(self.claude_dir.rglob("*.jsonl"))

        seen = set()
        for path in files:
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as f:
                    for line in f:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            entry = json.loads(line)
                        except json.JSONDecodeError:
                            continue

                        if entry.get("type") != "assistant":
                            continue
                        msg = entry.get("message", {}) or {}
                        usage = msg.get("usage")
                        if not usage:
                            continue

                        key = self._record_key(entry, line)
                        if key in seen:
                            continue
                        seen.add(key)

                        ts_raw = entry.get("timestamp")
                        try:
                            ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
                        except (AttributeError, ValueError):
                            continue

                        yield {
                            "timestamp": ts,
                            "model": msg.get("model", "unknown"),
                            "session_id": entry.get("sessionId"),
                            "input_tokens": usage.get("input_tokens", 0) or 0,
                            "output_tokens": usage.get("output_tokens", 0) or 0,
                            "cache_creation_tokens": usage.get(
                                "cache_creation_input_tokens", 0
                            )
                            or 0,
                            "cache_read_tokens": usage.get(
                                "cache_read_input_tokens", 0
                            )
                            or 0,
                        }
            except OSError:
                continue

    @staticmethod
    def period_key(ts: datetime, period: str) -> str:
        if period == "daily":
            return ts.strftime("%Y-%m-%d")
        if period == "weekly":
            iso_year, iso_week, _ = ts.isocalendar()
            return f"{iso_year}-W{iso_week:02d}"
        if period == "monthly":
            return ts.strftime("%Y-%m")
        raise ValueError(period)

    def aggregate(self, period: str, since=None, until=None):
        groups = defaultdict(
            lambda: {
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_creation_tokens": 0,
                "cache_read_tokens": 0,
                "cost": 0.0,
                "energy_wh": 0.0,
                "water_l": 0.0,
                "models": set(),
                "sessions": set(),
            }
        )

        for r in self.iter_usage_records():
            day = r["timestamp"].date()
            if since and day < since:
                continue
            if until and day > until:
                continue

            key = self.period_key(r["timestamp"], period)
            g = groups[key]
            g["input_tokens"] += r["input_tokens"]
            g["output_tokens"] += r["output_tokens"]
            g["cache_creation_tokens"] += r["cache_creation_tokens"]
            g["cache_read_tokens"] += r["cache_read_tokens"]
            g["models"].add(r["model"])
            if r["session_id"]:
                g["sessions"].add(r["session_id"])

            p = self.pricing_cache.price_for_model(r["model"])
            g["cost"] += (
                r["input_tokens"] * p["input_cost_per_token"]
                + r["output_tokens"] * p["output_cost_per_token"]
                + r["cache_creation_tokens"] * p["cache_creation_input_token_cost"]
                + r["cache_read_tokens"] * p["cache_read_input_token_cost"]
            )

            session_tokens = r["input_tokens"] + r["output_tokens"]
            g["energy_wh"] += session_tokens * self.WH_PER_TOKEN
            g["water_l"] += session_tokens * self.L_PER_TOKEN

        return dict(sorted(groups.items()))

    @staticmethod
    def print_table(groups: dict, period_label: str):
        if not groups:
            print("No usage data found.")
            return

        headers = [
            period_label,
            "Sessions",
            "Input",
            "Output",
            "Cache Create",
            "Cache Read",
            "Cost (USD)",
            "Energy (Wh)",
            "Water (L)",
            "Models",
        ]
        rows = []
        total = {
            "input_tokens": 0,
            "output_tokens": 0,
            "cache_creation_tokens": 0,
            "cache_read_tokens": 0,
            "cost": 0.0,
            "energy_wh": 0.0,
            "water_l": 0.0,
        }
        # Distinct across all rows: a session spanning periods counts once.
        all_sessions = set()
        for key, g in groups.items():
            rows.append(
                [
                    key,
                    f"{len(g['sessions']):,}",
                    f"{g['input_tokens']:,}",
                    f"{g['output_tokens']:,}",
                    f"{g['cache_creation_tokens']:,}",
                    f"{g['cache_read_tokens']:,}",
                    f"${g['cost']:.2f}",
                    f"{g['energy_wh']:.1f}",
                    f"{g['water_l']:.3f}",
                    ", ".join(sorted(g["models"])),
                ]
            )
            for k in ("input_tokens", "output_tokens", "cache_creation_tokens",
                       "cache_read_tokens", "cost", "energy_wh", "water_l"):
                total[k] += g[k]
            all_sessions |= g["sessions"]

        rows.append(
            [
                "TOTAL",
                f"{len(all_sessions):,}",
                f"{total['input_tokens']:,}",
                f"{total['output_tokens']:,}",
                f"{total['cache_creation_tokens']:,}",
                f"{total['cache_read_tokens']:,}",
                f"${total['cost']:.2f}",
                f"{total['energy_wh']:.1f}",
                f"{total['water_l']:.3f}",
                "",
            ]
        )

        widths = [
            max(len(str(row[i])) for row in ([headers] + rows))
            for i in range(len(headers))
        ]

        def fmt_row(row):
            return " | ".join(str(c).ljust(widths[i]) for i, c in enumerate(row))

        sep = "-+-".join("-" * w for w in widths)
        print(fmt_row(headers))
        print(sep)
        for i, row in enumerate(rows):
            if row[0] == "TOTAL":
                print(sep)
            print(fmt_row(row))

    @staticmethod
    def groups_to_json(groups: dict) -> str:
        out = {}
        for key, g in groups.items():
            out[key] = {
                "sessions": len(g["sessions"]),
                "input_tokens": g["input_tokens"],
                "output_tokens": g["output_tokens"],
                "cache_creation_tokens": g["cache_creation_tokens"],
                "cache_read_tokens": g["cache_read_tokens"],
                "cost_usd": round(g["cost"], 4),
                "energy_wh": round(g["energy_wh"], 2),
                "water_l": round(g["water_l"], 4),
                "models": sorted(g["models"]),
            }
        return json.dumps(out, indent=2)
