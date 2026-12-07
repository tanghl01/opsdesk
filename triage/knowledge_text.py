"""Normalize Markdown imported into the knowledge index without executing its content."""

import re
import unicodedata

FRONT_MATTER = re.compile(r"\A(?P<delimiter>---|\+\+\+)\n(.*?)\n(?:(?P=delimiter)|\.\.\.)[ \t]*(?:\n|$)", re.DOTALL)
HTML_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
SHORTCODE = re.compile(r"\{\{[<%].*?[>%]\}\}", re.DOTALL)
IMAGE = re.compile(r"!\[[^\]\n]*\]\([^)\n]*\)")
LINK = re.compile(r"\[([^\]\n]+)\]\([^)\n]*\)")
URL = re.compile(r"https?://[^\s<>)]+")
FENCE = re.compile(r"(?ms)^[ \t]*(?P<marker>\x60{3,}|~{3,})[^\n]*\n.*?^[ \t]*(?P=marker)[ \t]*(?:\n|\Z)")


def split_front_matter(text):
    text = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n").strip()
    header = FRONT_MATTER.match(text)
    return (header[2], text[header.end():].strip()) if header else ("", text)


def index_text(text):
    for pattern in (HTML_COMMENT, SHORTCODE, IMAGE):
        text = pattern.sub(" ", text)
    return unicodedata.normalize("NFKC", URL.sub(" ", LINK.sub(r"\1", text)))


def clean_excerpt(text):
    text = FENCE.sub("\n", index_text(text))
    text = re.sub(r"</?[A-Za-z][^<>\n]*>", "", text)
    text = re.sub(r"(?m)^[ \t]*(?:\[[^\]\n]+\]:[^\n]+|[|][^\n]+)$", "", text)
    return re.sub(r"\n[ \t]*\n(?:[ \t]*\n)+", "\n\n", text).strip()
