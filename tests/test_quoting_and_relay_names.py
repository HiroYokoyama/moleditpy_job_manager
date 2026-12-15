"""Names that end a PowerShell string early, or that cp and mkdir read as options."""

import base64
import os
import shutil
import subprocess
import tempfile
import unittest

from job_manager import dialect
from job_manager.schedulers.windows import ps_quote

BASH = shutil.which("bash")
POWERSHELL = shutil.which("pwsh") or shutil.which("powershell")

#: What PowerShell's tokenizer takes as a single quote.
_PS_QUOTES = "'\u2018\u2019\u201a\u201b"


def read_ps_literal(text):
    """The value of the single-quoted literal at the start of ``text`` and what follows it.

    PowerShell's own rule: any quote character ends the string, unless the
    next character is a quote character too, when the pair is one literal quote.
    """
    assert text[0] in _PS_QUOTES
    value, i = [], 1
    while i < len(text):
        if text[i] in _PS_QUOTES:
            if i + 1 < len(text) and text[i + 1] in _PS_QUOTES:
                value.append(text[i + 1])
                i += 2
                continue
            return "".join(value), text[i + 1 :]
        value.append(text[i])
        i += 1
    raise AssertionError(f"unterminated literal: {text!r}")


class TestPowerShellQuotesEveryQuote(unittest.TestCase):
    names = [f"Bob{q}s; Remove-Item x" for q in _PS_QUOTES] + [
        "\u2018all\u2019 \u201aof\u201b 'em'"
    ]

    def test_both_quoting_functions_keep_the_name_one_literal(self):
        for quote in (dialect.POWERSHELL.quote, ps_quote):
            for name in self.names:
                with self.subTest(quote=quote.__qualname__, name=name):
                    value, rest = read_ps_literal(quote(name))
                    self.assertEqual(value, name)
                    self.assertEqual(rest, "")

    @unittest.skipUnless(POWERSHELL, "needs PowerShell")
    def test_powershell_reads_it_back_unchanged(self):
        for name in self.names:
            with self.subTest(name=name):
                script = (
                    "[Console]::OutputEncoding = [Text.Encoding]::UTF8; "
                    f"Write-Output {ps_quote(name)}"
                )
                encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
                result = subprocess.run(
                    [POWERSHELL, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=60,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), name)


if __name__ == "__main__":
    unittest.main()
