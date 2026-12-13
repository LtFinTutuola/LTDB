"""
src/utils/article_code_normalizer.py
------------------------------------
Pure utility functions for:
  1. Normalizing article codes / barcodes corrupted by Excel / Python float stringification
     (e.g. "8058988424440.0" -> "8058988424440", "8.0566439538231e+23" -> "805664395382310000000000")
     without touching alphanumeric vendor codes such as "123E5" or "42E10".
  2. Stripping code separators uniformly across Python and SQL queries (never stripping '#').
  3. Extracting a checksum-verified 13-digit EAN-13 prefix for bidirectional 13 <-> 24 digit fallback.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation
import re
from typing import Optional

from src.services.barcode_service import calculate_ean13_checksum

_INT_FLOAT_RE = re.compile(r"^(\d+)\.0+$")
# Requires an explicit '+' or '-' sign after 'e'/'E' (as produced by Python str(float) / Excel scientific format)
# so alphanumeric supplier codes like "123E5" or "42E10" are never altered.
_SCI_FLOAT_RE = re.compile(r"^(\d+(?:\.\d+)?)[eE]([+-]\d+)$")
_SEPARATORS_RE = re.compile(r"[\s\-/\\|._*@]+")
SQL_CODE_SEPARATORS = ("-", " ", "/", "\\", "|", "_", ".", "*", "@")


def normalize_excel_article_code(raw: Optional[str]) -> Optional[str]:
    """
    Normalizes an incoming raw article code / barcode string:
      - Strips leading/trailing whitespace (returns None if empty or None).
      - Strips trailing '.0+' from integer floats ("8058988424440.0" -> "8058988424440").
      - Expands non-negative integral scientific notation with explicit sign
        ("8.0566439538231e+23" -> "805664395382310000000000").
      - Preserves all other vendor codes and barcodes verbatim.
    """
    if raw is None:
        return None
    cleaned = str(raw).strip()
    if not cleaned:
        return None

    m_int = _INT_FLOAT_RE.match(cleaned)
    if m_int:
        return m_int.group(1)

    m_sci = _SCI_FLOAT_RE.match(cleaned)
    if m_sci:
        try:
            dec = Decimal(cleaned)
            if dec >= 0 and dec == dec.to_integral_value():
                return format(dec.quantize(Decimal(1)), "f")
        except (InvalidOperation, ValueError):
            return cleaned

    return cleaned


def strip_code_separators(code: Optional[str]) -> str:
    """
    Lowercases `code` and strips common separator characters (excluding '#' wildcards),
    matching the exact SQL `func.replace` chain over `SQL_CODE_SEPARATORS`.
    """
    if not code:
        return ""
    return _SEPARATORS_RE.sub("", str(code).strip().lower())


def extract_valid_ean13_prefix(code: Optional[str]) -> Optional[str]:
    """
    If `code` consists solely of ASCII digits with length >= 13 and its first 13 digits
    satisfy the standard modulo-10 EAN-13 check digit, returns `code[:13]`.
    Otherwise returns None (preventing false prefix matches on non-EAN numeric codes).
    """
    if not code:
        return None
    s = str(code).strip()
    if len(s) < 13 or not s.isascii() or not s.isdigit():
        return None
    prefix13 = s[:13]
    expected_check = calculate_ean13_checksum(prefix13[:12])
    if int(prefix13[12]) == expected_check:
        return prefix13
    return None

