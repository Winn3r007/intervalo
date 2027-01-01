import os
import unittest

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


if __name__ == "__main__":
    unittest.main()
