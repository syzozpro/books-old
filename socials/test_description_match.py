import json
import unittest

from socials.description_match import DescriptionMatcher, compact_profiles


class DescriptionMatchTest(unittest.TestCase):
    def setUp(self):
        self.profiles = compact_profiles({
            100: "Railway keeper. Restore the magnetic locomotives at Frostvale Observatory. "
                 "Gather stardust and crystal lanterns.",
            200: "Railway keeper. Guide the bioluminescent jellyfish through saltwater "
                 "caverns under the abyssal archipelago.",
        })
        self.matcher = DescriptionMatcher(json.loads(json.dumps(self.profiles)))

    def test_compact_and_deterministic(self):
        words = "orchard harvest vineyard strawberries pumpkins beehives windmill cornfield " \
                "cattle sunrise dusk plough crops livestock pasture stable barley wagon tractor"
        docs = {1: "Railway keeper " + words, 2: "railway keeper railway conductor", 3: ""}
        profiles = compact_profiles(docs)
        self.assertEqual(profiles[1], words.split()[:16])
        self.assertEqual(profiles[2], ["conductor", "railway", "keeper"])
        self.assertNotIn(3, profiles)
        self.assertEqual(profiles, compact_profiles(dict(reversed(list(docs.items())))))

    def test_no_social_text_urls_or_repetition_as_evidence(self):
        for text in (
            "https://site.example/frostvale/observatory/magnetic/locomotives",
            "www.example.com/magnetic/locomotives/stardust/lanterns",
            "Subscribe for Frostvale observatory magnetic locomotives",
            "📢 Follow me for Frostvale observatory magnetic locomotives",
            "@frostvale #observatory #magnetic #locomotives",
            "Frostvale " * 10 + "railway keeper",
            "gameplay walkthrough gaming subscribe steam adventure video",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.matcher.match("Frostvale", text), [])

    def test_watch_next_is_not_evidence_for_the_current_video(self):
        extra = "magnetic locomotives\n• frostvale observatory"
        current = "Jellyfish and saltwater caverns across the archipelago"
        for heading in ("Watch Next: ", "🎮 WATCH NEXT：\n", "Watch next\n", "Watch Next ➡ "):
            with self.subTest(heading=heading):
                self.assertEqual(self.matcher.match("", heading + extra), [])
                self.assertEqual(self.matcher.match("", current + "\n" + heading + extra), [200])

    def test_repeated_hyphens_and_unclosed_markup(self):
        text = "a-" * 5000 + "\n" + "[url" * 5000 + "\nmagnetic locomotives frostvale observatory"
        self.assertEqual(self.matcher.match("", text), [100])

    def test_compaction_never_makes_common_terms_rare(self):
        shared = "apples branches forests vines"
        unique = "orchard harvest vineyard strawberries pumpkins beehives windmill cornfield " \
                 "cattle sunrise dusk plough crops livestock pasture stable"
        profiles = compact_profiles({1: shared, 2: unique + " " + shared})
        self.assertEqual(profiles.anchor_counts, {1: 0, 2: 16})
        self.assertEqual(profiles[1], shared.split())
        self.assertEqual(profiles[2], unique.split())
        for source in (profiles, json.loads(json.dumps(profiles))):
            matcher = DescriptionMatcher(source)
            self.assertEqual(matcher.match("", shared), [])
            self.assertEqual(matcher.match("", shared, {1}), [])
            self.assertEqual(matcher.match("", unique), [2])

    def test_distinctive_terms_allow_rewording_and_ignore_title_cues(self):
        self.assertEqual(self.matcher.match("A cold morning",
            "Found the Observatory in FROSTVALE. These locomotives need magnetic coils!"), [100])
        self.assertEqual(self.matcher.match("", "Jellyfish and saltwater caverns across the archipelago"), [200])
        self.assertEqual(self.matcher.match("Frostvale observatory magnetic locomotives", None), [])
        self.assertEqual(self.matcher.match("Frostvale observatory", "railway keeper"), [])

    def test_ambiguous_title_limits_search(self):
        short = "Stardust, observatory and lanterns."
        self.assertEqual(self.matcher.match("Railway Keeper", short), [])
        self.assertEqual(self.matcher.match("Railway Keeper", short, {100, 200}), [100])
        self.assertEqual(self.matcher.match("Railway Keeper", short, {200}), [])
        self.assertEqual(self.matcher.match("Railway Keeper", short, set()), [])

    def test_tie_and_close_runner_up_abstain(self):
        mixed = "Magnetic locomotives frostvale stardust jellyfish saltwater caverns"
        self.assertEqual(self.matcher.match("", mixed), [])
        self.assertEqual(self.matcher.match("", mixed + " abyssal"), [])
        self.assertEqual(self.matcher.match("", mixed + " observatory lanterns"), [100])

    def test_title_can_only_add_distinct_supporting_words(self):
        mixed = "Magnetic locomotives frostvale stardust crystals jellyfish saltwater caverns"
        self.assertEqual(self.matcher.match("Frostvale stardust stardust", mixed), [])
        self.assertEqual(self.matcher.match("Observatory lanterns", mixed), [100])

    def test_common_terms_and_duplicate_profiles_cannot_decide(self):
        description = "Violet quartz biscuits eagles"
        docs = {i: description for i in range(10)}
        self.assertEqual(compact_profiles(docs), {})
        self.assertEqual(DescriptionMatcher({1: description.lower().split(), 2: description.lower().split()})
                         .match("", description), [])

    def test_unicode_normalization_and_length(self):
        profiles = compact_profiles({1: "Étoiles 雪山探検 神秘探索 HÉRITAGE 二〇二六年 🌊 " + "x" * 41})
        self.assertEqual(profiles[1], ["étoiles", "雪山探検", "神秘探索", "héritage"])
        self.assertEqual(DescriptionMatcher(profiles).match("", "雪山探検 神秘探索 E\u0301toiles héritage"), [1])
