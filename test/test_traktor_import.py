"""Tests for importing downloaded files into the Traktor collection/playlist."""

from __future__ import annotations

import difflib
import os
import shutil
import sys
import tempfile
import time
import unittest
import xml.etree.ElementTree as ET

import traktor_import as ti


def make_nml(lib_dir: str, files: list[str],
             playlists: list[tuple[str, str, list[str]]]) -> str:
    """A tiny Traktor NML: collection entries for ``files`` (in ``lib_dir``) and
    playlists as (folder, playlist name, file names from ``files``)."""
    drive, rest = os.path.splitdrive(os.path.abspath(lib_dir))
    vol = drive or ""
    parts = [p for p in rest.replace("\\", "/").split("/") if p]
    dir_raw = "/:" + "/:".join(parts) + "/:" if parts else "/:"
    entries = "".join(
        f'<ENTRY TITLE="Track {i + 1}" ARTIST="Artist {i + 1}">'
        f'<LOCATION DIR="{dir_raw}" FILE="{ti.xml_escape(name)}" VOLUME="{vol}" VOLUMEID="x"></LOCATION>'
        f'<INFO PLAYTIME="200"></INFO></ENTRY>\n'
        for i, name in enumerate(files))
    folders: dict[str, list[tuple[str, list[str]]]] = {}
    order: list[str] = []
    for folder, name, pl_files in playlists:
        if folder not in folders:
            folders[folder] = []
            order.append(folder)
        folders[folder].append((name, pl_files))
    nodes = []
    for folder in order:
        sub = []
        for name, pl_files in folders[folder]:
            rows = "".join(
                f'<ENTRY><PRIMARYKEY TYPE="TRACK" KEY="{ti.xml_escape(vol + dir_raw + f)}"></PRIMARYKEY></ENTRY>\n'
                for f in pl_files)
            sub.append(
                f'<NODE TYPE="PLAYLIST" NAME="{ti.xml_escape(name)}">'
                f'<PLAYLIST ENTRIES="{len(pl_files)}" TYPE="LIST" UUID="u-{name}">\n{rows}</PLAYLIST></NODE>\n')
        nodes.append(
            f'<NODE TYPE="FOLDER" NAME="{ti.xml_escape(folder)}"><SUBNODES COUNT="{len(sub)}">\n'
            + "".join(sub) + "</SUBNODES></NODE>\n")
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="no" ?>\n'
        '<NML VERSION="20"><HEAD PROGRAM="Traktor Pro 4"></HEAD>\n'
        f'<COLLECTION ENTRIES="{len(files)}">\n{entries}</COLLECTION>\n'
        '<PLAYLISTS><NODE TYPE="FOLDER" NAME="$ROOT"><SUBNODES COUNT="' + str(len(nodes)) + '">\n'
        + "".join(nodes) + "</SUBNODES></NODE></PLAYLISTS></NML>")


class TraktorImportTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="po-ti-")
        self.lib = os.path.join(self.tmp, "lib")
        self.dlf = os.path.join(self.lib, "DLF")
        os.makedirs(self.dlf)
        # existing files in a sub-folder of the library
        self.existing = ["01. Alpha One.aiff", "02. Beta Two.mp3"]
        for f in self.existing:
            with open(os.path.join(self.dlf, f), "wb") as fh:
                fh.write(b"x")
        self.nml = os.path.join(self.tmp, "collection.nml")
        with open(self.nml, "w", encoding="utf-8", newline="") as fh:
            fh.write(make_nml(self.dlf, self.existing, [
                ("DnB", "DLF", ["01. Alpha One.aiff"]),          # Alpha is in the playlist
                ("DnB", "Other", ["02. Beta Two.mp3"]),           # Beta is in the collection only
                ("DnB", "Sub", ["01. Alpha One.aiff"]),           # a same-named playlist in Sub
            ]))
        self.new_file = os.path.join(self.dlf, "New Artist - New Song (Remix) [x].aiff")
        with open(self.new_file, "wb") as fh:
            fh.write(b"x")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_location_and_primary_key(self):
        path = os.path.join(self.dlf, "Artist - Title.aiff")
        vol, dir_raw, filename = ti.location_from_path(path)
        self.assertEqual(filename, "Artist - Title.aiff")
        self.assertEqual(vol, os.path.splitdrive(os.path.abspath(path))[0].upper())
        self.assertTrue(dir_raw.startswith("/:") and dir_raw.endswith("/:"))
        self.assertIn("/:DLF/:", dir_raw)
        self.assertEqual(ti.primary_key(path), f"{vol}{dir_raw}{filename}")

    def test_parse_playlists_and_keys(self):
        text = open(self.nml, encoding="utf-8", newline="").read()
        nodes = ti.parse_playlists(text)
        displays = [n["display"] for n in nodes]
        self.assertEqual(displays, ["DnB / DLF", "DnB / Other", "DnB / Sub"])
        dlf = ti.find_playlist(text, "DnB / DLF")
        self.assertEqual(len(ti.playlist_keys(text, dlf)), 1)
        coll = ti.parse_collection(text)
        self.assertEqual(len(coll), 2)

    def test_plan_import(self):
        # new file -> added; existing-in-collection-only -> present_in_collection;
        # already in playlist -> already_in_playlist; nonexistent -> missing_files
        other = os.path.join(self.dlf, "02. Beta Two.mp3")
        alpha = os.path.join(self.dlf, "01. Alpha One.aiff")
        gone = os.path.join(self.dlf, "nope.mp3")
        plan = ti.plan_import(self.nml, "DnB / DLF", [self.new_file, other, alpha, gone])
        self.assertEqual(plan["error"], "")
        self.assertEqual([os.path.basename(a["path"]) for a in plan["added"]],
                         [os.path.basename(self.new_file)])
        self.assertEqual([os.path.basename(a["path"]) for a in plan["present_in_collection"]],
                         ["02. Beta Two.mp3"])
        self.assertEqual([os.path.basename(a["path"]) for a in plan["already_in_playlist"]],
                         ["01. Alpha One.aiff"])
        self.assertEqual(plan["missing_files"], [gone])

    def test_plan_unknown_playlist(self):
        plan = ti.plan_import(self.nml, "DnB / Nope", [self.new_file])
        self.assertIn("not found", plan["error"])
        self.assertEqual(plan["added"], [])

    def test_import_adds_entry_and_playlist_item_and_backs_up(self):
        before = open(self.nml, encoding="utf-8", newline="").read()
        res = ti.import_files(self.nml, "DnB / DLF", [self.new_file])
        self.assertEqual(res["error"], "")
        self.assertEqual(res["added_count"], 1)
        self.assertEqual(res["added_to_playlist_count"], 1)
        self.assertTrue(os.path.isfile(res["backup"]))
        self.assertEqual(open(res["backup"], encoding="utf-8", newline="").read(), before)

        after = open(self.nml, encoding="utf-8", newline="").read()
        # still valid XML
        ET.fromstring(after.encode("utf-8"))
        # collection grew by one and has the new file
        coll = ti.parse_collection(after)
        self.assertEqual(len(coll), 3)
        self.assertIn(ti.primary_key(self.new_file), coll)
        # the playlist now has 2 entries (its ENTRIES attr too), the others unchanged
        dlf = ti.find_playlist(after, "DnB / DLF")
        self.assertEqual(dlf["entries"], "2")
        self.assertEqual(len(ti.playlist_keys(after, dlf)), 2)
        self.assertEqual(ti.find_playlist(after, "DnB / Other")["entries"], "1")
        self.assertEqual(len(ti.playlist_keys(after, ti.find_playlist(after, "DnB / Sub"))), 1)
        # the edit is surgical: only the collection count line, the new entry
        # line, the edited PLAYLIST line and its appended PRIMARYKEY lines change
        diff = [l for l in difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="", n=0)
                if l[:1] in "+-" and not l.startswith(("+++", "---"))]
        self.assertLessEqual(len(diff), 8)
        # every unchanged line survives byte-for-byte
        self.assertEqual(len(before.splitlines()), len(after.splitlines()) - 3)

    def test_import_is_idempotent(self):
        r1 = ti.import_files(self.nml, "DnB / DLF", [self.new_file])
        self.assertEqual(r1["added_count"], 1)
        text1 = open(self.nml, encoding="utf-8", newline="").read()
        r2 = ti.import_files(self.nml, "DnB / DLF", [self.new_file])
        self.assertEqual(r2["added_count"], 0)
        self.assertEqual(r2["added_to_playlist_count"], 0)
        self.assertEqual(r2["already_in_playlist"][0]["path"], self.new_file)
        text2 = open(self.nml, encoding="utf-8", newline="").read()
        self.assertEqual(text1, text2)

    def test_import_existing_collection_file_only_adds_to_playlist(self):
        beta = os.path.join(self.dlf, "02. Beta Two.mp3")
        before = open(self.nml, encoding="utf-8", newline="").read()
        res = ti.import_files(self.nml, "DnB / DLF", [beta])
        self.assertEqual(res["added_count"], 0)
        self.assertEqual(res["added_to_playlist_count"], 1)
        after = open(self.nml, encoding="utf-8", newline="").read()
        self.assertEqual(len(ti.parse_collection(after)), 2)   # no duplicate collection entry
        self.assertEqual(len(ti.playlist_keys(after, ti.find_playlist(after, "DnB / DLF"))), 2)
        # the collection section itself is untouched (no new ENTRY added)
        def coll_section(t):
            return t[t.find("<COLLECTION"):t.find("</COLLECTION>")]
        self.assertEqual(coll_section(before), coll_section(after))

    def test_import_escapes_xml_special_characters(self):
        # & and ' are valid in file names (Windows forbids < > " in a name)
        sub = os.path.join(self.dlf, "Rock & Roll's")
        os.makedirs(sub, exist_ok=True)
        path = os.path.join(sub, "It's a Track & More.aiff")
        with open(path, "wb") as fh:
            fh.write(b"x")
        res = ti.import_files(self.nml, "DnB / DLF", [path])
        self.assertEqual(res["error"], "")
        with open(self.nml, encoding="utf-8", newline="") as fh:
            after = fh.read()
        ET.fromstring(after.encode("utf-8"))
        coll = ti.parse_collection(after)
        self.assertIn(ti.primary_key(path), coll)
        self.assertIn("&amp;", after)
        # the key in the playlist is escaped too and matches the collection key
        keys = ti.playlist_keys(after, ti.find_playlist(after, "DnB / DLF"))
        self.assertIn(ti.primary_key(path), keys)

    def test_import_into_playlist_that_has_children(self):
        # a playlist nested deep: pick the right one by full display path
        deep = ti.find_playlist(open(self.nml, encoding="utf-8", newline="").read(), "DnB / Sub")
        self.assertIsNotNone(deep)
        res = ti.import_files(self.nml, "DnB / Sub", [self.new_file])
        self.assertEqual(res["added_to_playlist_count"], 1)
        after = open(self.nml, encoding="utf-8", newline="").read()
        self.assertEqual(len(ti.playlist_keys(after, ti.find_playlist(after, "DnB / Sub"))), 2)
        self.assertEqual(len(ti.playlist_keys(after, ti.find_playlist(after, "DnB / DLF"))), 1)

    def test_new_entry_uses_the_spotify_track_title_and_artist(self):
        # "14 - Power.flac": the name's left part is a track number, not the
        # artist — the entry gets the Spotify track's artist/title instead
        path = os.path.join(self.dlf, "14 - Power.flac")
        with open(path, "wb") as fh:
            fh.write(b"x")
        ti.import_files(self.nml, "DnB / DLF", [path],
                        track={"title": "Power", "artist": "Netsky, Urbandawn"})
        after = open(self.nml, encoding="utf-8", newline="").read()
        c = ti.parse_collection(after)
        e = c[ti.primary_key(path)]
        self.assertEqual(e["title"], "Power")
        self.assertEqual(e["artist"], "Netsky")

    def test_existing_entry_metadata_is_fixed_on_reimport(self):
        # an entry with wrong metadata ("14 - Power" title, no artist)
        path = os.path.join(self.dlf, "14 - Power.flac")
        with open(path, "wb") as fh:
            fh.write(b"x")
        ti.import_files(self.nml, "DnB / DLF", [path])
        text = open(self.nml, encoding="utf-8", newline="").read()
        self.assertIn('TITLE="Power" ARTIST="14"', text)     # the old buggy guess
        track = {"title": "Power", "artist": "Netsky, Urbandawn"}
        plan = ti.plan_import(self.nml, "DnB / DLF", [path], track=track)
        self.assertEqual(len(plan["already_in_playlist"]), 1)
        self.assertEqual([f["artist"] for f in plan["metadata_to_fix"]], ["14"])
        res = ti.import_files(self.nml, "DnB / DLF", [path], track=track)
        self.assertEqual(res["fixed_metadata"], 1)
        after = open(self.nml, encoding="utf-8", newline="").read()
        c = ti.parse_collection(after)
        e = c[ti.primary_key(path)]
        self.assertEqual(e["title"], "Power")
        self.assertEqual(e["artist"], "Netsky")
        self.assertEqual(len(ti.playlist_keys(after, ti.find_playlist(after, "DnB / DLF"))), 2)
        plan2 = ti.plan_import(self.nml, "DnB / DLF", [path], track=track)
        self.assertEqual(plan2["metadata_to_fix"], [])

    def test_import_missing_nml_raises(self):
        with self.assertRaises(ValueError):
            ti.import_files(os.path.join(self.tmp, "nope.nml"), "DnB / DLF", [self.new_file])


if __name__ == "__main__":
    unittest.main()
