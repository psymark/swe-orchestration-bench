"""API-equivalent dollars for Claude and Codex token counts (DESIGN §7, §8).

Prices come from the newest `pricing/*.yaml`. Token counts arrive per vendor, model and prompt
band (bench/usage/_jsonl.py). A model the file doesn't name is charged at its vendor's highest
rate in each class: the names come from agent-writable files, so an unknown name must never be
cheaper than a known one.
"""

from __future__ import annotations

import functools
from dataclasses import dataclass
from pathlib import Path

from bench.data import Fields, load_yaml_mapping
from bench.errors import FormatError
from bench.paths import REPO_ROOT
from bench.usage import _jsonl, claude, codex

PRICING_DIR = REPO_ROOT / "pricing"
VENDORS = {"anthropic": claude.CLASSES, "openai": codex.CLASSES}
BAND_FLOOR = {"base": 0, "100k+": 100_000, "272k+": 272_000}


@dataclass(frozen=True)
class Rates:
    base: dict[str, float]
    long: dict[str, float] | None
    above: int | None

    def for_band(self, band: str) -> dict[str, float]:
        if self.long is not None and self.above is not None and BAND_FLOOR[band] >= self.above:
            return self.long
        return self.base


@dataclass(frozen=True)
class Pricing:
    version: str
    models: dict[str, dict[str, Rates]]  # vendor -> model -> rates
    ceiling: dict[str, dict[str, float]]  # vendor -> the highest rate per class

    def cost(self, vendor: str, tokens: dict[str, dict[str, dict[str, int]]]) -> dict:
        """USD for one vendor's token counts, with the models charged at the ceiling."""
        known = self.models[vendor]
        total = 0.0
        unpriced = []
        for model, bands in tokens.items():
            rates = known.get(model)
            if rates is None:
                unpriced.append(model)
            for band, counts in bands.items():
                if band not in BAND_FLOOR:
                    raise FormatError(f"unknown price band {band!r}")
                r = rates.for_band(band) if rates else self.ceiling[vendor]
                total += sum(counts.get(k, 0) * r[k] for k in VENDORS[vendor]) / 1e6
        return {"usd": round(total, 8), "unpriced_models": sorted(unpriced)}

    def total(self, claude_tokens: dict, codex_tokens: dict) -> float:
        return round(
            self.cost("anthropic", claude_tokens)["usd"] + self.cost("openai", codex_tokens)["usd"],
            6,
        )


def _rates(f: Fields, classes: tuple[str, ...]) -> dict[str, float]:
    out = {}
    for k in classes:
        v = f.num(k)
        if v < 0:
            raise FormatError(f"{f.where}.{k}: negative price")
        out[k] = v
    return out


def load(path: Path) -> Pricing:
    f = Fields(str(path), load_yaml_mapping(path))
    version = f.str("version")
    models: dict[str, dict[str, Rates]] = {}
    ceiling: dict[str, dict[str, float]] = {}
    for vendor, classes in VENDORS.items():
        vf = f.sub(vendor)
        table = {}
        for name in list(vf.doc):
            if not _jsonl.MODEL_RE.fullmatch(name):
                raise FormatError(f"{vf.where}: bad model name {name!r}")
            mf = vf.sub(name)
            base = _rates(mf, classes)
            lf = mf.sub("long_context", required=False)
            long = above = None
            if lf is not None:
                above = lf.int("above")
                if above not in BAND_FLOOR.values() or above == 0:
                    raise FormatError(f"{lf.where}.above must be one of 100000, 272000")
                long = _rates(lf, classes)
                lf.done()
            mf.done()
            table[name] = Rates(base, long, above)
        vf.done()
        if not table:
            raise FormatError(f"{vf.where}: no models")
        models[vendor] = table
        ceiling[vendor] = {
            k: max(r[k] for rates in table.values() for r in (rates.base, rates.long) if r)
            for k in classes
        }
    f.done()
    return Pricing(version, models, ceiling)


@functools.cache
def current() -> Pricing:
    files = sorted(PRICING_DIR.glob("*.yaml"))
    if not files:
        raise FormatError("no pricing/*.yaml")
    return load(files[-1])
