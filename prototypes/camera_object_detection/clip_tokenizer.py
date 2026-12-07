"""PROTOTYPE (unqualified Fixture): a stdlib-only CLIP BPE tokenizer for YOLOE text prompts.

Equivalent to ``clip.clip.tokenize`` (OpenAI CLIP, MIT licence) for the class names this
prototype accepts: ASCII letters, digits, spaces, hyphens and apostrophes. For those inputs
CLIP's ``ftfy``/HTML clean-up is a no-op and its ``\\p{L}`` / ``\\p{N}`` regex classes reduce to
``[a-z]`` / ``[0-9]``, so neither the ``clip`` package nor ``ftfy``/``regex`` is needed. The
vocabulary is the pinned local ``bpe_simple_vocab_16e6.txt.gz``.
"""

from __future__ import annotations

import gzip
import re
from functools import lru_cache
from pathlib import Path

CONTEXT_LENGTH = 77
SOT, EOT = "<|startoftext|>", "<|endoftext|>"
ALLOWED_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 '\-]*$")
# CLIP's pattern restricted to ASCII (input is validated against ALLOWED_NAME first).
_PATTERN = re.compile(r"'s|'t|'re|'ve|'m|'ll|'d|[a-z]+|[0-9]|[^\sa-z0-9]+", re.IGNORECASE)


def _bytes_to_unicode() -> dict[int, str]:
    bs = list(range(ord("!"), ord("~") + 1)) + list(range(ord("¡"), ord("¬") + 1)) + list(range(ord("®"), ord("ÿ") + 1))
    cs = bs[:]
    n = 0
    for b in range(256):
        if b not in bs:
            bs.append(b)
            cs.append(256 + n)
            n += 1
    return dict(zip(bs, (chr(c) for c in cs), strict=True))


def _pairs(word: tuple[str, ...]) -> set[tuple[str, str]]:
    return {(word[i], word[i + 1]) for i in range(len(word) - 1)}


class ClipTokenizer:
    def __init__(self, vocab_path: Path) -> None:
        with gzip.open(vocab_path, "rt", encoding="utf-8") as stream:
            lines = stream.read().split("\n")
        merges = [tuple(line.split()) for line in lines[1 : 49152 - 256 - 2 + 1]]
        self.byte_encoder = _bytes_to_unicode()
        vocab = list(self.byte_encoder.values())
        vocab += [v + "</w>" for v in vocab]
        vocab += ["".join(m) for m in merges]
        vocab += [SOT, EOT]
        self.encoder = {token: index for index, token in enumerate(vocab)}
        self.ranks = {m: i for i, m in enumerate(merges)}
        self.sot, self.eot = self.encoder[SOT], self.encoder[EOT]
        self._cache: dict[str, str] = {}

    def _bpe(self, token: str) -> str:
        if token in self._cache:
            return self._cache[token]
        word: tuple[str, ...] = (*token[:-1], token[-1] + "</w>")
        pairs = _pairs(word)
        if not pairs:
            return token + "</w>"
        while True:
            bigram = min(pairs, key=lambda pair: self.ranks.get(pair, float("inf")))
            if bigram not in self.ranks:
                break
            first, second = bigram
            merged: list[str] = []
            i = 0
            while i < len(word):
                try:
                    j = word.index(first, i)
                except ValueError:
                    merged.extend(word[i:])
                    break
                merged.extend(word[i:j])
                i = j
                if word[i] == first and i < len(word) - 1 and word[i + 1] == second:
                    merged.append(first + second)
                    i += 2
                else:
                    merged.append(word[i])
                    i += 1
            word = tuple(merged)
            if len(word) == 1:
                break
            pairs = _pairs(word)
        result = " ".join(word)
        self._cache[token] = result
        return result

    def encode(self, text: str) -> list[int]:
        if not ALLOWED_NAME.match(text):
            raise ValueError("Class names may use only letters, digits, spaces, hyphens and apostrophes.")
        text = " ".join(text.split()).lower()
        ids: list[int] = []
        for token in _PATTERN.findall(text):
            token = "".join(self.byte_encoder[b] for b in token.encode("utf-8"))
            ids.extend(self.encoder[piece] for piece in self._bpe(token).split(" "))
        return ids

    def tokenize(self, texts: list[str]) -> list[list[int]]:
        """Token ids padded to 77 like ``clip.tokenize(texts, truncate=True)``."""
        rows = []
        for text in texts:
            ids = [self.sot, *self.encode(text), self.eot]
            if len(ids) > CONTEXT_LENGTH:
                ids = ids[:CONTEXT_LENGTH]
                ids[-1] = self.eot
            rows.append(ids + [0] * (CONTEXT_LENGTH - len(ids)))
        return rows


@lru_cache(maxsize=2)
def load_tokenizer(vocab_path: Path) -> ClipTokenizer:
    return ClipTokenizer(vocab_path)
