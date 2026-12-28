import unittest

from socials.inventory import known_ids, split_videos, video_id


class InventoryTest(unittest.TestCase):
    def test_watch_and_share_links(self):
        for url in (
            "https://www.youtube.com/watch?v=AbC_d-12345",
            "https://youtube.com/watch?list=abc&v=AbC_d-12345&t=1",
            "https://M.YOUTUBE.COM/watch?v=AbC_d-12345#t=34",
            "https://youtu.be/AbC_d-12345?si=test",
        ):
            with self.subTest(url=url):
                self.assertEqual(video_id(url), "AbC_d-12345")

    def test_reject_invalid_or_ambiguous_links(self):
        for url in (
            None, 123, "", "AbC_d-12345", "/watch?v=AbC_d-12345",
            "https://www.youtube.com/shorts/AbC_d-12345",
            "https://www.youtube.com/shorts/AbC_d-12345?v=AbC_d-12345",
            "https://youtube.com/playlist?v=AbC_d-12345",
            "https://youtube.com/watch?list=AbC_d-12345",
            "https://youtube.com/watch?v=AbC_d-12345&v=",
            "https://youtube.com/watch?v=AbC_d-12345&v=ABCDEFGHIJK",
            "https://youtube.com/watch?v=AbC_d-12345%2F",
            "https://youtube.com/watch?v=AbC_d-1234!",
            "https://youtube.com/watch?v=AbC_d-1234\n5",
            "https://youtu.be/AbC_d-12345?v=ABCDEFGHIJK",
            "https://youtu.be/AbC_d-12345/more",
            "https://youtu.be/AbC_d-1234",
            "https://youtu.be/AbC_d-123456",
            "https://youtube.com.evil.example/watch?v=AbC_d-12345",
            "https://user@youtube.com/watch?v=AbC_d-12345",
            "https://youtu.be:123/AbC_d-12345",
            "ftp://youtu.be/AbC_d-12345",
        ):
            with self.subTest(url=url), self.assertRaises(ValueError):
                video_id(url)

    def test_known_urls_preserve_order_and_case(self):
        urls = ["https://youtu.be/AbC_d-12345", "https://youtube.com/watch?v=abc_d-12345",
                "https://www.youtube.com/watch?v=AbC_d-12345&t=90"]
        self.assertEqual(known_ids(urls), ["AbC_d-12345", "abc_d-12345"])
        with self.assertRaises(ValueError):
            known_ids(urls + ["https://youtube.com/shorts/AbC_d-12345"])

    def test_new_rows_and_all_known_refreshes_once(self):
        rows = [{"video_id": "new00000001", "title": "Keep this row"},
                {"video_id": "old00000001"},
                {"video_id": "new00000001", "title": "Duplicate"},
                {"video_id": "new00000002"}]
        known = ["old00000002", "old00000001", "old00000002"]
        self.assertEqual(split_videos(rows, known), ([rows[0], rows[3]], known[:2]))
        self.assertEqual(split_videos([], known), ([], known[:2]))
        self.assertEqual(split_videos(rows, []), ([rows[0], rows[1], rows[3]], []))
        self.assertEqual(split_videos([], known_ids([])), ([], []))

    def test_reject_incomplete_inventory(self):
        for rows, known in (([{}], []), ([{"video_id": "invalid"}], []), ([], [None])):
            with self.subTest(rows=rows, known=known), self.assertRaises(ValueError):
                split_videos(rows, known)

    def test_expired_uploads_are_neither_discovered_nor_refreshed(self):
        rows = [{"video_id": vid} for vid in ("expired0001", "new00000001", "old00000001", "expired0001")]
        self.assertEqual(split_videos(rows, ["old00000001"], expired=["expired0001"]),
                         ([rows[1]], ["old00000001"]))
        self.assertEqual(split_videos(rows[:1], [], ["expired0001"]), ([], []))
        with self.assertRaises(ValueError):
            split_videos(rows, ["expired0001"], ["expired0001"])
        with self.assertRaises(ValueError):
            split_videos(rows, [], ["invalid"])
