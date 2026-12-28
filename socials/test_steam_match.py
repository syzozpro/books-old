import unittest

from socials.steam_match import SteamMatcher


class SteamMatchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.match = SteamMatcher({
            10: "Hades", 20: "Hades II", 30: "Elden Ring™", 40: "Portal",
            50: "Portal 2", 60: "Inside", 70: "Control", 80: "No Man’s Sky",
            90: "The Last", 100: "The Last Stand", 101: "THE LAST: STAND®",
            110: "R.E.P.O.", 120: "Stardew Valley", 130: "Terraria",
            140: "First Look", 150: "I", 160: "2026", 170: "猫の冒険",
            180: "Hollow Knight", 190: "Hollow Knight: Silksong",
            200: "Lost in the Forest", 210: "Out of Control", 220: "What Happened",
            230: "The End", 240: "GAME OVER", 250: "Minecraft Dungeons", 260: "Rust",
            270: "1080p", 280: "Speed Run", 290: "WITHOUT", 300: "Reveal", 310: "Benchmark",
            320: "The Final Boss", 330: "FinAle", 340: "Controller", 350: "The Return",
            360: "Coming Soon", 370: "Legendary", 380: "Lucky Block",
            390: "NBA 2K26",
        }).match

    def test_game_tag_requires_unique_whole_name_before_links(self):
        exact = SteamMatcher({1: "Dust: Fall", 2: "Dust Fall", 3: "Another Game"})
        self.assertEqual(exact.match("Another Game", "Steam App ID: 3", game="DUST: FALL"), [1])
        self.assertEqual(exact.match("Another Game", game="Unknown Card"), [3])
        link = "Steam App ID: 10"
        for game, expected in (("Hades II", 20), ("control", 70), ("猫の冒険", 170),
                               ("The Last Stand", 100), ("The Last - Stand", 10), ("Portal 3", 10), ("", 10)):
            self.assertEqual(self.match("Stardew Valley", link, game=game), [expected])
        match = SteamMatcher({1462040: "FINAL FANTASY VII REMAKE INTERGRADE",
                              2909400: "FINAL FANTASY VII REBIRTH", 10: "Arsenal"}).match
        self.assertEqual(match("ARSENAL BOSS", link, game="Final Fantasy VII Remake"), [1462040])
        self.assertEqual(match("", game="Final Fantasy VII Rebirth"), [2909400])
        self.assertEqual(match("", game="Final Fantasy VII"), [])
        self.assertEqual(self.match("", game="Final Fantasy VII Remake"), [])

    def test_card_edition_suffix_only_after_whole_title(self):
        games = {3240220: "Grand Theft Auto V Enhanced", 2: "Another Game",
                 3: "Grand Theft Auto IV", 4: "Grand Theft Auto VI: Other Story",
                 5: "Portal 2 Enhanced", 6: "A Small World Definitive Edition"}
        match = SteamMatcher(games).match
        self.assertEqual(match("Another Game", game="Grand Theft Auto V", game_year=2013), [3240220])
        self.assertEqual(match("", game="Grand Theft Auto 5"), [3240220])
        self.assertEqual(match("", game="A Small World"), [6])
        for label in ("Grand Theft Auto", "Grand Theft Auto VI", "Portal 2"):
            self.assertEqual(match("", game=label), [])
        games[7] = "Grand Theft Auto V Special Edition"
        self.assertEqual(SteamMatcher(games).match("", game="Grand Theft Auto V"), [])
        games[8] = "Grand Theft Auto V"
        self.assertEqual(SteamMatcher(games).match("", game="Grand Theft Auto V"), [8])

    def test_red_alert_store_bundles(self):
        games = {2229840: "Command & Conquer Red Alert™, Counterstrike™ and The Aftermath™",
                 2229850: "Command & Conquer Red Alert™ 2 and Yuri’s Revenge™",
                 17480: "Command & Conquer™ Red Alert™ 3",
                 24800: "Command & Conquer: Red Alert 3 - Uprising"}
        match = SteamMatcher(games).match
        generic = "Command & Conquer: Red Alert"
        for title, expected in (("Red Alert | Cycle", 2229840), ("Red Alert2 on CnCNet", 2229850),
                                ("Red Alert II", 2229850), ("Yuri’s Revenge", 2229850),
                                ("Red Alert 3", 17480), ("Red Alert 3 - Uprising", 24800)):
            self.assertEqual(match(title, game=generic), [expected])
        self.assertEqual(match("Desert", "Steam App ID: 17480", game=generic+" 2"), [2229850])
        self.assertEqual(match("Red Alert 2", "Steam App ID: 17480", game=generic), [17480])
        for other in ["Red Alert 4", "Red Alert 20", "Red Alert", "Red Alert #2", "Red Alert | 2"]:
            self.assertEqual(match(other), [])
            self.assertEqual(match("", game=other), [])
        games[2229850] = "Unrelated"
        self.assertEqual(SteamMatcher(games).match("Red Alert 2"), [])

    def test_article_and_recommendations_do_not_override_evidence(self):
        match = SteamMatcher({1:"The Exodus", 2:"Exodus", 3:"EXODUS"}).match
        self.assertEqual(match("I Played The EXODUS Demo"), [])
        self.assertEqual(match("The Exodus of the Horde", game="Warcraft III"), [])
        self.assertEqual(match("The Exodus", game="The Exodus"), [1])
        self.assertEqual(self.match("Elden Ring", "Watch next: https://store.steampowered.com/app/10/"), [30])

    def test_edition_aliases_in_title_and_ties(self):
        match = SteamMatcher({1:"Grand Theft Auto V Enhanced", 2:"Grand Theft Auto IV: The Complete Edition"}).match
        self.assertEqual(match("Grand Theft Auto V gameplay"), [1])
        self.assertEqual(match("Grand Theft Auto 5 Enhanced"), [1])
        self.assertEqual(match("Grand Theft Auto IV"), [2])
        self.assertEqual(match("Grand Theft Auto VI"), [])
        match = SteamMatcher({1:"The Grand Adventure Enhanced", 2:"The Grand Adventure Special Edition",
                              3:"Different Title"}).match
        self.assertEqual(match("Different Title", game="The Grand Adventure"), [])

    def test_description_ids_override_title_in_order(self):
        description = ("https://store.steampowered.com/app/20/Hades_II/?l=english\n"
                       "Steam App ID: 10\nSteamAppID=20\nstore.steampowered.com/app/60\n"
                       "steam://rungameid/30\nhttps://steamcommunity.com/app/50/")
        self.assertEqual(self.match("Portal gameplay", description), [20, 10, 60, 30, 50])

    def test_no_free_text_or_bare_numbers_from_description(self):
        for text in ("10, 20 and 30", "Steam account ID 10", "Steam: 10", "Steam App ID: 999",
                     "Hades II gameplay", "store.steampowered.com/sub/20", "steam://run/20abc",
                     "store.steampowered.com/app/20.bad", "https://evilstore.steampowered.com/app/20",
                     "https://not.example/store.steampowered.com/app/20", "Steam App ID: 20.7"):
            with self.subTest(text=text):
                self.assertEqual(self.match("Elden Ring gameplay", text), [30])

    def test_normalization_and_mentions(self):
        self.assertEqual(self.match("NO MAN'S SKY — No Mans Sky gameplay"), [80])
        self.assertEqual(self.match("[R.E.P.O.] gameplay"), [110])
        self.assertEqual(self.match("【猫の冒険】"), [170])
        self.assertEqual(self.match("Stardew Valley vs Terraria | Hades II review"), [120, 130, 20])
        self.assertEqual(self.match("My first ELDEN RING run"), [30])

    def test_joined_catalog_hyphen_and_ambiguous_compounds(self):
        games = {241930: "Middle-earth™: Shadow of Mordor™", 99: "Another Game"}
        title = "MiddleEarth Shadow of Mordor Gameplay 4 (No Commentary)"
        matcher = SteamMatcher(games)
        self.assertEqual(matcher.match(title), [241930])
        self.assertEqual(matcher.match(title, "Steam App ID: 99"), [99])
        self.assertEqual(matcher.match("Middle Earth Shadow of Mordor review"), [241930])
        self.assertEqual(matcher.match("AnotherGame gameplay"), [])
        games[100] = "MiddleEarth Shadow of Mordor"
        self.assertEqual(SteamMatcher(games).match(title), [])

    def test_unicode_separators_and_versions(self):
        for separator in ("│", "┃", "║", "｜"):
            self.assertEqual(self.match(f"Terraria {separator} New adventure"), [130])
            self.assertEqual(self.match(f"Stardew {separator} Valley"), [])
        self.assertEqual(self.match("Terraria 1.4.3.2 - 500 Finches vs ALL Bosses"), [130])
        self.assertEqual(self.match("Terraria v1.4 Gameplay"), [130])
        self.assertEqual(self.match("Portal 2 version 1.5"), [50])
        self.assertEqual(self.match("Portal 3 gameplay"), [])

    def test_full_names_anywhere_in_video_title(self):
        match = SteamMatcher({1: "Dirt Town", 2: "The Long Drive", 3: "Dear Passengers",
                              4: "Dear Passenger", 5: "Terraria"}).match
        for title, expected in (
            ("We Hired a PROFESSIONAL to Mine Iron in Dirt Town?!", 1),
            ("dirt town is back", 1),
            ("i just found DIRT TOWN again", 1),
            ("The Long Drive Finally Got a New Update!!", 2),
            ("I Played a Clone of Dear Passengers", 3),
            ("i played dear passsenger", 4),
            ("My Terraria world vanished", 5),
        ):
            with self.subTest(title=title):
                self.assertEqual(match(title), [expected])
                self.assertEqual(match(title, "Steam App ID: 5"), [5])
        self.assertEqual(match("Dirt Township"), [])
        self.assertEqual(match("The long desert drive"), [])
        self.assertEqual(SteamMatcher({4534960: "Dear Passengers"}).match(
            "i played dear passsenger"), [4534960])

    def test_catalog_separator_and_rejected_sequel(self):
        from socials.sync_plan import SteamGames
        games = SteamGames()
        games.update({1: "The Ghost", 2: "The Ghost Train | 幽霊列車", 3: "Portal"})
        games.profiles = {3: ["observatory", "harbor", "bicameral", "starlight"]}
        matcher = SteamMatcher(games)
        self.assertEqual(matcher.match("The Ghost Train | 幽霊列車"), [2])
        terms = "Observatory harbor bicameral starlight"
        self.assertEqual(matcher.match("Secret test", terms), [3])
        self.assertEqual(matcher.match("Portal 3", terms), [])

    def test_catalog_word_collisions_do_not_displace_game(self):
        games = {1: "Iron", 2: "Dirt Town", **{i: f"Iron Fortress {i}" for i in range(3, 10)}}
        self.assertEqual(SteamMatcher(games).match("Mine Iron in Dirt Town?!"), [2])

    def test_mentions_survive_episode_and_platform_labels(self):
        matcher = SteamMatcher({1: "Monster Truck", 2: "BeamNG.drive", 3: "Swim", 4: "Call of Duty"})
        self.assertEqual(matcher.match("Cars vs Bus, Monster Truck #4 – BeamNG Drive"), [1, 2])
        self.assertEqual(matcher.match("Swim, KILL AND RUN | Call of Duty PS5 4K"), [3, 4])

    def test_most_specific_and_collisions(self):
        self.assertEqual(self.match("Portal 2 walkthrough | Portal gameplay"), [50, 40])
        self.assertEqual(self.match("Hollow Knight - Silksong gameplay"), [190])
        self.assertEqual(self.match("HADES II"), [20])
        self.assertEqual(self.match("Hades 2 gameplay"), [20])
        self.assertEqual(self.match("Hades 2's new weapons"), [20])
        self.assertEqual(self.match("Hades II’s new weapons"), [20])
        self.assertEqual(self.match("Hades III's new weapons"), [])
        matcher = SteamMatcher({1: "Resident Evil", 2: "Resident Evil 3", 3: "Garry's Mod"})
        self.assertEqual(matcher.match("Resident Evil 3's Final Boss Was INSANE"), [2])
        self.assertEqual(matcher.match("I installed Garry's Mod yesterday"), [3])
        self.assertEqual(SteamMatcher({1: "A 90's Adventure Game", 2: "Adventure Game"}).match(
            "A 90's Adventure Game"), [1])
        self.assertEqual(self.match("Portal #2 - challenging puzzles"), [40])
        self.assertEqual(self.match("Rust: my best run"), [260])
        self.assertEqual(self.match("The Last Stand gameplay"), [])
        self.assertEqual(self.match("The Last Stand", "Steam_App_ID: 101"), [101])

    def test_format_labels_do_not_add_games_or_override_explicit_ids(self):
        for title in ("1080p | Elden Ring", "Elden Ring - Reveal Trailer [1080p]",
                      "Elden Ring - Speed Run", "Elden Ring - Benchmark", "Elden Ring: Finale",
                      "Elden Ring without mods", "Elden Ring: The Final Boss - No Hit"):
            with self.subTest(title=title):
                self.assertEqual(self.match(title), [30])
        self.assertEqual(self.match("Minecraft - Reveal Trailer [1080p]"), [])
        self.assertEqual(self.match("NBA 2K26 - [4K60] Gameplay"), [390])
        self.assertEqual(self.match("Elden Ring", "Steam App ID: 270"), [270])

    def test_ratings_and_times_do_not_create_sequels(self):
        self.assertEqual(self.match("Portal | 2/10"), [40])
        self.assertEqual(self.match("Hades - 2:30 Speedrun"), [10])
        self.assertEqual(self.match("Portal 2 - 2/10 review"), [50])
        self.assertEqual(self.match("Portal 2 - 1080p 60 FPS"), [50])

    def test_weaker_labels_do_not_compete_with_explicit_game_context(self):
        self.assertEqual(self.match("Elden Ring - Controller"), [30])
        self.assertEqual(self.match("The Return | Terraria gameplay"), [130])
        self.assertEqual(self.match("Elden Ring gameplay | Controller"), [30])
        self.assertEqual(self.match("Terraria vs Elden Ring"), [130, 30])
        self.assertEqual(self.match("Elden Ring + Terraria"), [30, 130])
        self.assertEqual(self.match("Terraria - Coming Soon"), [130])
        self.assertEqual(self.match("Elden Ring - Legendary gameplay"), [30])
        self.assertEqual(self.match("Minecraft - Lucky Block"), [380])
        self.assertEqual(self.match("Gameplay: Elden Ring"), [30])

    def test_no_weak_substrings_or_unlisted_versions(self):
        for title in ("Inside my setup", "I'm losing control", "Take control of your life",
                      "I tried 2026 games", "First look at the game", "Portals", "SHADES",
                      "Hades III gameplay", "Hollow Knight Remastered", "Portal 3",
                      "Hades 3", "My Elden Ringworm story", "", None):
            with self.subTest(title=title):
                self.assertEqual(self.match(title), [])

    def test_ordinary_sentences_and_video_labels_in_the_catalog(self):
        # Names in ordinary sentences count even without any neighboring cue.
        self.assertEqual(self.match("I got lost in the forest at night"), [200])
        self.assertEqual(self.match("I am running out of control"), [210])
        for title in ("What happened to you?", "Minecraft - The End", "Fortnite | Game Over",
                      "I survived 100 days in Minecraft Hardcore", "Minecraft gameplay"):
            with self.subTest(title=title):
                self.assertEqual(self.match(title), [])
        self.assertEqual(self.match("Minecraft Dungeons gameplay"), [250])

    def test_record_input_and_invalid_id(self):
        matcher = SteamMatcher([{"appid": 10, "name": "Hades"}])
        self.assertEqual(matcher.match("Hades gameplay", None), [10])
        with self.assertRaises(ValueError):
            SteamMatcher({True: "Hades"})
