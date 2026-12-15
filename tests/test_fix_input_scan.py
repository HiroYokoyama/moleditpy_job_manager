"""Psi4's IEC units, and GAMESS's per-process memory."""

from __future__ import annotations

import unittest

from job_manager.input_scan import scan_text


class TestPsi4Units(unittest.TestCase):
    def test_gibibytes(self):
        found = scan_text("memory 4 GiB\nmolecule {\nH\n}\nenergy('scf')\n")
        self.assertEqual((found.program, found.memory_mb), ("Psi4", 4096))

    def test_mebibytes(self):
        found = scan_text("memory 500 mib\nmolecule {\nH\n}\nenergy('scf')\n")
        self.assertEqual(found.memory_mb, 500)


class TestGAMESS(unittest.TestCase):
    def test_a_per_process_figure_is_not_reported_as_the_total(self):
        found = scan_text(" $CONTRL SCFTYP=RHF $END\n $SYSTEM MWORDS=250 MEMDDI=0 $END\n")
        self.assertEqual(found.memory_mb, 0)


if __name__ == "__main__":
    unittest.main()
