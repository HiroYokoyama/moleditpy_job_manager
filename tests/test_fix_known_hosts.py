"""known_hosts patterns are ssh's, with only * and ? special."""

from __future__ import annotations

import os
import shutil
import tempfile
import unittest

from job_manager import known_hosts


class TestANonDefaultPort(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="fix_known_hosts_")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = os.path.join(self.tmp, "known_hosts")

    def lines(self):
        with open(self.path, encoding="utf-8") as handle:
            return [line for line in handle.read().splitlines() if line]

    def test_the_same_key_is_not_added_twice(self):
        self.assertTrue(known_hosts.append(self.path, "myhost", 2222, "ssh-ed25519", "AAAAKEY1"))
        self.assertFalse(known_hosts.append(self.path, "myhost", 2222, "ssh-ed25519", "AAAAKEY1"))
        self.assertEqual(self.lines(), ["[myhost]:2222 ssh-ed25519 AAAAKEY1"])

    def test_a_different_key_is_refused(self):
        known_hosts.append(self.path, "myhost", 2222, "ssh-ed25519", "AAAAKEY1")
        with self.assertRaises(known_hosts.KnownHostConflict):
            known_hosts.append(self.path, "myhost", 2222, "ssh-ed25519", "AAAAKEY2")
        self.assertEqual(len(self.lines()), 1)

    def test_the_key_on_file_is_found(self):
        known_hosts.append(self.path, "myhost", 2222, "ssh-ed25519", "AAAAKEY1")
        self.assertEqual(
            known_hosts.keys_for(self.path, "myhost", 2222), [("ssh-ed25519", "AAAAKEY1")]
        )
        self.assertEqual(known_hosts.keys_for(self.path, "myhost", 22), [])


class TestWildcards(unittest.TestCase):
    def test_star_and_question_mark(self):
        self.assertTrue(known_hosts._hosts_match("*.example.org", "node1.example.org"))
        self.assertTrue(known_hosts._hosts_match("node?.example.org", "node1.example.org"))
        self.assertTrue(known_hosts._hosts_match("[myhost]:*", "[myhost]:2222"))
        self.assertFalse(known_hosts._hosts_match("node?.example.org", "node12.example.org"))

    def test_brackets_are_literal(self):
        self.assertFalse(known_hosts._hosts_match("[ab]", "a"))
        self.assertTrue(known_hosts._hosts_match("[ab]", "[ab]"))

    def test_negation_still_wins(self):
        self.assertFalse(
            known_hosts._hosts_match("*.example.org,!bad.example.org", "bad.example.org")
        )


if __name__ == "__main__":
    unittest.main()
