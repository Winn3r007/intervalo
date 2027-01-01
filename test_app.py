import os
import unittest
import unittest.mock

os.environ.setdefault("SECRET_KEY", "test-only-secret-key")

import app as server


class MultiplayerTests(unittest.TestCase):
    def setUp(self):
        server.rooms.clear()
        server.player_rooms.clear()
        self.client1 = server.socketio.test_client(server.app)
        self.client2 = server.socketio.test_client(server.app)

    def tearDown(self):
        for client in (self.client1, self.client2):
            if client.is_connected():
                client.disconnect()
        server.rooms.clear()
        server.player_rooms.clear()

    @staticmethod
    def events(client, name):
        return [item for item in client.get_received() if item["name"] == name]

    def create_and_join(self):
        self.client1.emit("create_room", {"mode": "normal"})
        created = self.events(self.client1, "room_created")[0]["args"][0]
        self.client2.emit("join_room", {"room": created["room"]})
        joined = self.events(self.client2, "room_joined")[0]["args"][0]
        return created, joined

    def test_homepage_and_seo_routes(self):
        http = server.app.test_client()
        page = http.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"<h1", page.data)
        self.assertIn("O que é o Intervalo?".encode("utf-8"), page.data)
        self.assertEqual(http.get("/robots.txt").status_code, 200)
        self.assertEqual(http.get("/sitemap.xml").status_code, 200)

    def test_create_and_join_room(self):
        created, joined = self.create_and_join()
        self.assertEqual(created["room"], joined["room"])
        self.assertEqual(created["player"], 1)
        self.assertEqual(joined["player"], 2)
        self.assertTrue(created["reconnect_token"])
        self.assertTrue(joined["reconnect_token"])
        self.assertIsNotNone(server.rooms[created["room"]]["players"][2])

    def test_clue_validation_rejects_long_input(self):
        self.create_and_join()
        self.client1.emit("start_round")
        self.events(self.client1, "secret_number")
        self.client1.emit("submit_clue", {"word": "A" * 33})
        errors = self.events(self.client1, "error_message")
        self.assertTrue(errors)
        self.assertEqual(next(iter(server.rooms.values()))["game"].phase, "clue")

    def test_reconnect_requires_token_and_accepts_valid_token(self):
        created, _ = self.create_and_join()
        room_code = created["room"]
        token = created["reconnect_token"]

        self.client1.disconnect()
        self.assertIsNone(server.rooms[room_code]["players"][1])

        attacker = server.socketio.test_client(server.app)
        attacker.emit("rejoin_room", {
            "room": room_code, "player": 1, "reconnect_token": "wrong-token"
        })
        self.assertTrue(self.events(attacker, "error_message"))
        self.assertIsNone(server.rooms[room_code]["players"][1])

        reconnecting = server.socketio.test_client(server.app)
        reconnecting.emit("rejoin_room", {
            "room": room_code, "player": 1, "reconnect_token": token
        })
        joined = self.events(reconnecting, "room_joined")
        self.assertTrue(joined)
        self.assertIsNotNone(server.rooms[room_code]["players"][1])
        reconnecting.disconnect()
        attacker.disconnect()

    def test_reconnect_rejects_boolean_player_number(self):
        created, _ = self.create_and_join()
        attacker = server.socketio.test_client(server.app)
        attacker.emit("rejoin_room", {
            "room": created["room"],
            "player": True,
            "reconnect_token": created["reconnect_token"],
        })
        errors = self.events(attacker, "error_message")
        self.assertTrue(errors)
        self.assertEqual(errors[0]["args"][0]["message"], "Dados de reconexão inválidos.")
        attacker.disconnect()

    def test_screen_urls(self):
        http = server.app.test_client()
        for path in ("/criar", "/entrar", "/sala/ABCD", "/partida/ABCD", "/resultado/ABCD"):
            self.assertEqual(http.get(path).status_code, 200, path)

    def rejoin(self, data, token, player, **extra):
        client = server.socketio.test_client(server.app)
        client.emit("rejoin_room", {"room": data["room"], "player": player, "reconnect_token": token, **extra})
        return client, client.get_received()

    def test_vacant_slot_is_reserved(self):
        created, _ = self.create_and_join()
        self.client2.disconnect()
        stranger = server.socketio.test_client(server.app)
        stranger.emit("join_room", {"room": created["room"]})
        self.assertTrue(self.events(stranger, "error_message"))
        self.assertIsNone(server.rooms[created["room"]]["players"][2])

    def test_leave_then_return_by_code_restores_secret(self):
        created, _ = self.create_and_join()
        self.client1.emit("start_round")
        self.client1.emit("leave_room")
        self.client1.get_received()
        self.client1.emit("join_room", {"room": created["room"], "reconnect_token": created["reconnect_token"]})
        self.assertTrue(self.events(self.client1, "secret_number"))

    def test_takeover_only_with_flag(self):
        created, _ = self.create_and_join()
        _, received = self.rejoin(created, created["reconnect_token"], 1)
        self.assertIn("rejoin_failed", [e["name"] for e in received])
        _, received = self.rejoin(created, created["reconnect_token"], 1, takeover=True)
        self.assertIn("room_joined", [e["name"] for e in received])
        self.assertEqual(len(server.player_rooms), 2)

    def test_room_expires_and_old_timer_is_ignored(self):
        created, _ = self.create_and_join()
        code = created["room"]
        self.client1.disconnect()
        old = server.rooms[code]["reconnect_deadlines"][1]
        client, _ = self.rejoin(created, created["reconnect_token"], 1)
        with unittest.mock.patch.object(server.socketio, "sleep"), \
                unittest.mock.patch.object(server.socketio, "start_background_task"):
            server.close_disconnected_room(code, 1, old)
            self.assertIn(code, server.rooms)
            client.disconnect()
            server.close_disconnected_room(code, 1, server.rooms[code]["reconnect_deadlines"][1])
        self.assertNotIn(code, server.rooms)
        _, received = self.rejoin(created, created["reconnect_token"], 1)
        self.assertIn("rejoin_failed", [e["name"] for e in received])

    def test_modes_are_defined_by_server(self):
        expected = {"livre": (None, 3, 10), "padrao": (60, 3, 10),
                    "relampago": (40, 1, 10), "infinito": (60, 3, None)}
        for mode, values in expected.items():
            game = server.Game(mode)
            self.assertEqual((game.timer_seconds, game.max_lives, game.target), values)
        for invalid in ("hack", ["livre"], None):
            self.assertEqual(server.Game.DEFAULT_MODE, "padrao")
            client = server.socketio.test_client(server.app)
            client.emit("create_room", {"mode": invalid, "lives": 99})
            state = self.events(client, "room_state")[0]["args"][0]
            self.assertEqual((state["mode"], state["max_lives"]), ("padrao", 3))
            client.disconnect()

    def test_infinite_mode_does_not_stop_at_ten(self):
        game = server.Game("infinito")
        game.correct_answers = 50
        self.assertIsNone(game.is_game_over())
        game.lives = 0
        self.assertEqual(game.is_game_over(), "lose")

    def test_shuffle_syncs_and_is_blocked_after_start(self):
        created, _ = self.create_and_join()
        game = server.rooms[created["room"]]["game"]
        numbers = [e["number"] for e in game.elements]
        self.client1.get_received()
        for _ in range(20):
            before = {e["word"] for e in game.elements}
            self.client1.emit("shuffle_words")
            one = self.events(self.client1, "room_state")[-1]["args"][0]
            two = self.events(self.client2, "room_state")[-1]["args"][0]
            self.assertEqual(one["elements"], two["elements"])
            self.assertFalse(before & {e["word"] for e in game.elements})
        self.assertEqual(numbers, [e["number"] for e in game.elements])
        self.client1.emit("start_round")
        words = [e["word"] for e in game.elements]
        self.client1.emit("shuffle_words")
        self.assertTrue(self.events(self.client1, "error_message"))
        self.assertEqual(words, [e["word"] for e in game.elements])

    def test_timer_comes_from_server(self):
        self.create_and_join()
        self.client1.emit("start_round")
        state = self.events(self.client2, "round_started")[0]["args"][0]["state"]
        self.assertTrue(59000 < state["timer_ms"] <= 60000)

    def test_both_disconnect_and_return(self):
        created, joined = self.create_and_join()
        self.client1.disconnect()
        self.client2.disconnect()
        for data, number in ((created, 1), (joined, 2)):
            _, received = self.rejoin(created, data["reconnect_token"], number)
            self.assertIn("room_joined", [e["name"] for e in received])
        self.assertTrue(all(server.rooms[created["room"]]["players"].values()))

    def test_home_order(self):
        page = server.app.test_client().get("/").get_data(as_text=True)
        marks = ['id="lobbyArea"', 'class="main-logo-img"', 'class="ad-slot ad-side"', 'class="ad-slot"', 'id="about-title"', 'class="mode-list"', 'Jogue em dupla']
        positions = [page.index(mark) for mark in marks]
        self.assertEqual(positions, sorted(positions))

    def test_only_host_shuffles_and_guest_recommends(self):
        created, _ = self.create_and_join()
        game = server.rooms[created["room"]]["game"]
        words = [e["word"] for e in game.elements]
        self.client1.get_received()
        self.client2.emit("shuffle_words")
        self.assertTrue(self.events(self.client2, "error_message"))
        self.client2.emit("recommend_shuffle")
        self.assertTrue(self.events(self.client1, "shuffle_recommended"))
        self.assertEqual(words, [e["word"] for e in game.elements])
        self.client2.emit("recommend_shuffle")
        self.assertFalse(self.events(self.client1, "shuffle_recommended"))
        self.client1.emit("recommend_shuffle")
        self.assertTrue(self.events(self.client1, "error_message"))


if __name__ == "__main__":
    unittest.main()
