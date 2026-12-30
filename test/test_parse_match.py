"""Parser + matcher unit tests with synthetic fixtures."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(os.path.dirname(HERE), "src")
for p in (SRC, HERE):
    if p not in sys.path:
        sys.path.insert(0, p)

import match  # noqa: E402
import parse  # noqa: E402
from fixtures import NML  # noqa: E402
from parse import SpotifyTrack, TraktorTrack  # noqa: E402


class ParseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="po-parse-")
        self.nml = os.path.join(self.tmp, "collection.nml")
        with open(self.nml, "w", encoding="utf-8") as fh:
            fh.write(NML)

    def test_resolve_nml_path(self):
        p = parse.resolve_nml_path("X:", "/:Music/:_Lib/:", "a.mp3")
        self.assertEqual(p, "X:\\Music\\_Lib\\a.mp3")
        self.assertEqual(parse.resolve_nml_path("X:", "/:x/:", "a.mp3"), "X:\\x\\a.mp3")

    def test_nml_collection(self):
        lib = parse.parse_nml(self.nml, check_files=False)
        self.assertEqual(len(lib.collection), 6)
        self.assertIn("X:/:Music/:_Lib/:02. Beta.mp3", lib.collection)
        self.assertEqual(lib.collection["X:/:Music/:_Lib/:02. Beta.mp3"].title, "Beta")
        self.assertEqual(lib.collection["X:/:Music/:_Lib/:02. Beta.mp3"].playtime, 235.0)

    def test_nml_playlist_tree(self):
        lib = parse.parse_nml(self.nml, check_files=False)
        by_display = {p.display: p for p in lib.playlists}
        self.assertEqual(by_display["Genre / Big List"].folder, "Genre")
        self.assertEqual(len(by_display["Genre / Big List"].track_keys), 4)
        self.assertEqual(by_display["Genre / Tiny"].folder, "Genre")
        self.assertIn("Top rated", by_display)
        self.assertEqual(by_display["Top rated"].track_keys, [])  # smartlist
        self.assertIn("Empty", by_display)
        self.assertNotIn("$ROOT", " ".join(by_display))

    def test_playlist_entry_keys_resolve_to_collection(self):
        lib = parse.parse_nml(self.nml, check_files=False)
        for pl in lib.playlists:
            for key in pl.track_keys:
                self.assertIn(key, lib.collection, f"{pl.display}: {key}")

    def test_duplicate_playlist_names_get_suffix(self):
        nml = NML.replace('NAME="Tiny"', 'NAME="Big List"')
        with open(self.nml, "w", encoding="utf-8") as fh:
            fh.write(nml)
        lib = parse.parse_nml(self.nml, check_files=False)
        names = [p.name for p in lib.playlists]
        self.assertIn("Big List", names)
        self.assertIn("Big List (2)", names)

    def test_parse_spotify_csv_multi_playlist(self):
        csv = """Track name,Artist name,Album,Playlist name,ISRC,Spotify - id
"Alpha","Artist A","Album 1","List One","AAAA1111111","sp1"
"Beta","Artist C","Album 2","List One","BBBB2222222","sp2"
"Other","Someone","X","Other List","CCC","sp3"
"""
        path = os.path.join(self.tmp, "lib.csv")
        with open(path, "w", encoding="utf-8-sig") as fh:
            fh.write(csv)
        pls = parse.parse_spotify_csv(path)
        names = {p.name: p for p in pls}
        self.assertEqual(set(names), {"List One", "Other List"})
        self.assertEqual(len(names["List One"].tracks), 2)
        self.assertEqual(names["List One"].tracks[0].title, "Alpha")
        self.assertEqual(names["List One"].tracks[0].artist, "Artist A")
        self.assertEqual(names["List One"].tracks[0].isrc, "AAAA1111111")

    def test_parse_spotify_csv_simple_title_artist(self):
        path = os.path.join(self.tmp, "Some List.csv")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("Title,Artist\nAlpha (remix),Artist A\n\"Beta (edit)\",\"Artist C feat. Guest\"\n")
        pls = parse.parse_spotify_csv(path)
        self.assertEqual(len(pls), 1)
        self.assertEqual(pls[0].name, "Some List")
        self.assertEqual(pls[0].tracks[0].artist, "Artist A")
        self.assertIn("Artist C", pls[0].tracks[1].artist)

    def test_parse_m3u(self):
        path = os.path.join(self.tmp, "set.m3u8")
        with open(path, "w", encoding="utf-8") as fh:
            fh.write("#EXTM3U\n#EXTINF:-1,Artist A - Alpha\nX:/x/a.mp3\n#EXTINF:-1,Beta\nX:/x/b.mp3\n")
        pl = parse.parse_m3u(path)
        self.assertEqual(pl.name, "set")
        self.assertEqual([t.title for t in pl.tracks], ["Alpha", "Beta"])
        self.assertEqual(pl.tracks[0].artist, "Artist A")


def T(title, artist, seconds=0.0):
    return TraktorTrack(key=title, title=title, artist=artist, path="", exists=True, playtime=seconds)


class MatchTests(unittest.TestCase):
    def test_title_variants(self):
        self.assertEqual(match.title_key("Alpha (feat. Someone)"), "alpha")
        self.assertEqual(match.title_base("Gamma (Remix)"), "gamma")
        self.assertEqual(match.title_similarity("Alpha", "Alpha"), 1.0)
        self.assertGreater(match.title_similarity("Gamma (extended remix)", "Gamma - Remix"), 0.8)

    def test_artist_tokens(self):
        self.assertEqual(match.artist_tokens("Artist D, Artist E"), match.artist_tokens("Artist D & Artist E"))
        self.assertEqual(match.artist_tokens("Artist A & Artist B"), match.artist_tokens("Artist A, Artist B"))

    def test_combined_title_matches_bare_title(self):
        """Traktor title 'Artist - Title' vs Spotify title + artist."""
        score, t, a, _ = match.score_pair(
            "Alpha", "Artist A & Artist B", 0.0,
            "Artist A & Artist B - Alpha", "", 226.0)
        self.assertGreaterEqual(score, match.MIN_SCORE)
        self.assertGreaterEqual(t, 0.9)

        # and the other direction (Spotify combined, Traktor bare)
        score2, *_ = match.score_pair(
            "Artist A & Artist B - Alpha", "", 0.0,
            "Alpha", "Artist A & Artist B", 226.0)
        self.assertGreaterEqual(score2, match.MIN_SCORE)

    def test_bare_title_matches_combined_with_artist(self):
        score, *_ = match.score_pair("Beta", "Artist C", 0.0,
                                     "Artist C - Beta", "", 235.0)
        self.assertGreaterEqual(score, match.MIN_SCORE)

    def test_remix_suffix_understood(self):
        score, t, a, _ = match.score_pair(
            "Gamma - Gamma Remix", "Artist D", 0.0,
            "Gamma (Ext Remix)", "Artist D & Artist E", 204.0)
        self.assertGreaterEqual(score, match.MIN_SCORE)
        bad, *_ = match.score_pair("Delta (Vol.4)", "Artist F", 0.0,
                                   "Delta", "Artist F", 198.0)
        self.assertGreaterEqual(bad, match.MIN_SCORE)

    def test_different_songs_do_not_match(self):
        score, *_ = match.score_pair("Go On", "YUSSI", 0.0, "On & On", "Some Band", 200.0)
        self.assertLess(score, match.MIN_SCORE)
        score, *_ = match.score_pair("Breathe", "Artist X", 0.0, "Breathe in", "Artist Y", 200.0)
        self.assertLess(score, match.MIN_SCORE)
        score, *_ = match.score_pair("Miracle Maker", "Artist X", 0.0, "Epsilon", "Artist G", 150.0)
        self.assertLess(score, match.MIN_SCORE)

    def test_greedy_one_to_one(self):
        cands = [T("Alpha", "Artist A"), T("Beta", "Artist C")]
        tracks = [SpotifyTrack("Alpha", "Artist A", duration_ms=1000),
                  SpotifyTrack("Alpha", "Artist A", duration_ms=1000),
                  SpotifyTrack("Beta", "Artist C")]
        idx = match.build_title_index(cands)
        res = match.match_tracks(tracks, idx)
        self.assertEqual(len(res), 2)  # only 2 candidates for 3 tracks
        self.assertEqual(sorted(c.traktor_index for c in res.values()), [0, 1])

    def test_best_candidate_wins_duplicate_titles(self):
        # same title, different artist: the right artist should win
        cands = [T("On & On", "Somebody Else"), T("On & On", "Right Artist")]
        tracks = [SpotifyTrack("On & On", "Right Artist")]
        res = match.match_tracks(tracks, match.build_title_index(cands))
        self.assertEqual(res[0].traktor_index, 1)

    def test_token_pruning_keeps_rare_tokens(self):
        cands = [T(f"Track {i}", "Artist") for i in range(30)]
        idx = match.build_title_index(cands)
        self.assertNotIn("track", idx.token)  # appears in all 30 -> pruned
        self.assertIn("alpha", match.build_title_index([T("Alpha Beta", "X")]).token)

    def test_short_title_words_still_find_their_entry(self):
        # "Dr No" has no word of 3+ chars: the token index has nothing for it,
        # so it must fall back to the short words / the whole list
        cands = [T("Dr No", "A.M.C"), T("Tsubaki", "Monrroe"), T("Other Song", "X")]
        tracks = [SpotifyTrack("Dr No", "A.M.C")]
        res = match.match_tracks(tracks, match.build_title_index(cands))
        self.assertIn(0, res)
        self.assertEqual(res[0].traktor_index, 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
