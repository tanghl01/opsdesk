"""Mask common credential formats before saving free text or passing it to a model."""

import re

ASSIGNMENT = re.compile(
    r'''(?ix)(?P<key>["']?(?:authorization|api[-_ ]?key|access[-_ ]?token|refresh[-_ ]?token|
    password|passwd|client[-_ ]?secret)["']?\s*[:=]\s*)
    (?P<value>"[^"\n]*"|'[^'\n]*'|(?:bearer|basic)\s+[^\s,;]+|[^\s,;]+)''')
BEARER = re.compile(r"(?i)\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{12,}")
PRIVATE_KEY = re.compile(r"-----BEGIN [^-]*PRIVATE KEY-----.*?(?:-----END [^-]*PRIVATE KEY-----|\Z)", re.DOTALL)
JWT = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b")


def redact(text):
    text = PRIVATE_KEY.sub("[已脱敏的私钥]", text)
    text = ASSIGNMENT.sub(lambda match: match["key"] + "[已脱敏]", text)
    text = BEARER.sub("[已脱敏的认证值]", text)
    return JWT.sub("[已脱敏的令牌]", text)
