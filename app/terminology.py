"""Conservative normalization of technical model spellings, without changing facts."""
from __future__ import annotations

import re

GPU_MODELS = ("A100", "A800", "A10", "A40", "H100", "H200", "H800",
              "B100", "B200", "V100", "T4", "L4", "L40")
ASR_DOMAIN_TERMS = "Cadence, EDA, ChipStack, Virtuoso, Innovus, NVIDIA, GPU, CUDA, A100, H100, H200."


def transcription_prompt(user_prompt: str, *, glossary: bool) -> str | None:
    """Supply opted-in domain spellings to ASR, preserving the user's hints."""
    hints = [user_prompt.strip()]
    if glossary:
        hints.append(ASR_DOMAIN_TERMS)
    return "\n".join(hint for hint in hints if hint) or None


MODEL_TRANSLATION_GUIDANCE = (
    "Preserve alphanumeric model names literally, including their letters and digits. "
    "A100 is a GPU model, not a quantity of 100. For example, 'eight A100 GPUs' "
    "means '8 块 A100 GPU', never '800 块 GPU'. "
)

_KNOWN = re.compile(r"(?<![A-Za-z0-9])(?:" + "|".join(GPU_MODELS) + r")(?![A-Za-z0-9])", re.I)
_SPACED = re.compile(
    r"(?<![A-Za-z0-9])(" + "|".join(model[0] + r"[ \t-]+" + model[1:] for model in GPU_MODELS)
    + r")(?![A-Za-z0-9])", re.I,
)


def normalize_model_names(text: str) -> str:
    def replace(match: re.Match[str]) -> str:
        # A bare 'a 100 dollar budget' is ordinary speech. Require direct
        # hardware context for spaced forms; explicit hyphenated IDs are safe.
        before, after = text[:match.start()], text[match.end():]
        if ("-" in match[0]
                or re.search(r"\b(?:NVIDIA|Nvidia's)\s*$", before, re.I)
                or re.match(r"\s*(?:GPUs?|graphics cards?|accelerators?)\b", after, re.I)):
            return re.sub(r"[ \t-]", "", match[0]).upper()
        return match[0]

    return _KNOWN.sub(lambda m: m[0].upper(), _SPACED.sub(replace, text))


# Model IDs are distinct from quantities: 100 cannot satisfy A100 or vice versa.
_MODEL = re.compile(r"(?<![A-Za-z0-9])(?:[A-Za-z]+[A-Za-z-]*\d+[A-Za-z0-9-]*)(?![A-Za-z0-9])")


def model_spans(text: str) -> list[re.Match[str]]:
    return list(_MODEL.finditer(text))
