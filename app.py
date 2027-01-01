import math
import os
import random
import secrets
import time

from flask import Flask, render_template, request, Response
from flask_socketio import SocketIO, emit, join_room, leave_room

from game import Game


app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY")
if not app.config["SECRET_KEY"]:
    raise RuntimeError("Defina a variável de ambiente SECRET_KEY antes de iniciar o servidor.")

# Same-origin por padrão; não liberar conexões cross-origin indiscriminadamente.
socketio = SocketIO(app)


RECONNECT_SECONDS = 60

rooms = {}
player_rooms = {}


def generate_room_code():
    characters = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"

    while True:
        code = "".join(
            secrets.choice(characters)
            for _ in range(4)
        )

        if code not in rooms:
            return code


def get_room():
    room_code = player_rooms.get(request.sid)

    if room_code is None:
        return None, None

    room = rooms.get(room_code)

    if room is None:
        return None, None

    return room_code, room


def public_game_state(room):
    game = room["game"]

    timer_seconds = timer_ms = None
    if room.get("timer_deadline") is not None and game.phase in ("clue", "guessing"):
        timer_seconds = max(
            0,
            math.ceil(room["timer_deadline"] - time.time())
        )

        timer_ms = max(0, int((room["timer_deadline"] - time.time()) * 1000))

    players_connected = sum(
        sid is not None
        for sid in room["players"].values()
    )

    return {
        "lives": game.lives,
        "max_lives": game.max_lives,
        "correct_answers": game.correct_answers,
        "elements": game.elements,
        "current_player": game.current_player,
        "phase": game.phase,
        "mode": game.mode,
        "target": game.target,
        "started": len(game.used_numbers) > 3,
        "timer_seconds": timer_seconds,
        "timer_ms": timer_ms,
        "players_connected": players_connected,
        "max_players": 2,
    }


def player_number(room, sid):
    for number, player_sid in room["players"].items():
        if player_sid == sid:
            return number

    return None


@app.route("/")
@app.route("/criar")
@app.route("/entrar")
@app.route("/sala/<code>")
@app.route("/partida/<code>")
@app.route("/resultado/<code>")
def index(code=None):
    return render_template("index.html", modes=Game.MODE_SETTINGS, default_mode=Game.DEFAULT_MODE)

@app.route("/robots.txt")
def robots():
    content = """User-agent: *
Allow: /

Sitemap: https://intervalo.enzonic.dev/sitemap.xml
"""
    return Response(content, mimetype="text/plain")


@app.route("/sitemap.xml")
def sitemap():
    content = """<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
    <url>
        <loc>https://intervalo.enzonic.dev/</loc>
    </url>
</urlset>
"""
    return Response(content, mimetype="application/xml")

def emit_round_timeout(room_code, round_id):
    socketio.sleep(rooms.get(room_code, {}).get("game", Game()).timer_seconds or 0)

    room = rooms.get(room_code)
    if room is None or room.get("round_id") != round_id:
        return

    game = room["game"]
    if game.phase not in ("clue", "guessing"):
        return

    secret_number = game.current_number
    clue = game.current_word
    correct_position = game.get_correct_position()
    between_min = None
    between_max = None

    if correct_position is not None:
        elements = game.elements
        between_min = elements[correct_position - 1]["number"] if correct_position > 0 else 0
        between_max = elements[correct_position]["number"] if correct_position < len(elements) else 100

    game.timeout_round()
    room["timer_deadline"] = None

    socketio.emit(
        "round_result",
        {
            "correct": False,
            "timed_out": True,
            "chosen_position": None,
            "correct_position": correct_position,
            "number": secret_number,
            "clue": clue,
            "between_min": between_min,
            "between_max": between_max,
            "state": public_game_state(room),
        },
        to=room_code,
    )

    if game.phase in ("win", "lose"):
        socketio.emit(
            "game_over",
            {
                "result": game.phase,
                "state": public_game_state(room),
            },
            to=room_code,
        )
    else:
        socketio.emit(
            "next_round",
            {"state": public_game_state(room)},
            to=room_code,
        )


@socketio.on("create_room")
def create_room(data=None):

    if request.sid in player_rooms:
        emit("error_message", {
            "message": "Você já está em uma partida."
        })
        return

    mode = data.get("mode") if isinstance(data, dict) else None
    if not isinstance(mode, str) or mode not in Game.MODE_SETTINGS:
        mode = Game.DEFAULT_MODE

    code = generate_room_code()

    rooms[code] = {
        "game": Game(mode),
        "mode": mode,
        "round_id": 0,
        "timer_deadline": None,
        "reconnect_deadlines": {},
        "players": {
            1: request.sid,
            2: None
        },
        "reconnect_tokens": {
            1: secrets.token_urlsafe(32),
            2: None,
        }
    }

    player_rooms[request.sid] = code

    join_room(code)

    emit("room_created", {
        "room": code,
        "player": 1,
        "reconnect_token": rooms[code]["reconnect_tokens"][1],
    })

    emit(
        "room_state",
        public_game_state(rooms[code])
    )


@socketio.on("join_room")
def join_existing_room(data):

    if request.sid in player_rooms:
        emit("error_message", {
            "message": "Você já está em uma partida."
        })
        return

    if not isinstance(data, dict):
        emit("error_message", {
            "message": "Dados inválidos."
        })
        return

    code = data.get("room", "")

    if not isinstance(code, str):
        emit("error_message", {
            "message": "Código da sala inválido."
        })
        return

    code = code.strip().upper()

    if len(code) != 4:
        emit("error_message", {
            "message": "O código deve ter 4 caracteres."
        })
        return

    room = rooms.get(code)

    if room is None:
        emit("error_message", {
            "message": "Sala não encontrada."
        })
        return

    for number in (1, 2):
        if room["players"][number] is None and token_matches(room, number, data.get("reconnect_token")):
            attach_player(code, room, number)
            return

    if room["reconnect_tokens"][2] is not None:
        emit("error_message", {
            "message": "Essa sala já está cheia."
        })
        return

    room["players"][2] = request.sid
    room["reconnect_tokens"][2] = secrets.token_urlsafe(32)
    player_rooms[request.sid] = code

    join_room(code)

    emit("room_joined", {
        "room": code,
        "player": 2,
        "reconnect_token": room["reconnect_tokens"][2],
    })

    socketio.emit(
        "room_state",
        public_game_state(room),
        to=code
    )


@socketio.on("shuffle_words")
def shuffle_words():
    room_code, room = get_room()

    if room is None:
        emit("error_message", {"message": "Você não está em uma sala."})
        return

    if player_number(room, request.sid) != 1:
        emit("error_message", {"message": "Só o jogador 1 pode trocar as palavras."})
        return

    if not room["game"].shuffle_words():
        emit("error_message", {"message": "A partida já começou."})
        return

    socketio.emit("room_state", public_game_state(room), to=room_code)


@socketio.on("recommend_shuffle")
def recommend_shuffle():
    room_code, room = get_room()

    if room is None or player_number(room, request.sid) != 2:
        emit("error_message", {"message": "Só o jogador 2 pode recomendar o shuffle."})
        return

    game = room["game"]
    if game.phase != "waiting" or len(game.used_numbers) > 3:
        emit("error_message", {"message": "A partida já começou."})
        return

    host = room["players"][1]
    if host is None:
        emit("error_message", {"message": "O jogador 1 está desconectado."})
        return

    if time.time() - room.get("recommended_at", 0) < 5:
        emit("error_message", {"message": "Aguarde alguns segundos para recomendar de novo."})
        return

    room["recommended_at"] = time.time()
    socketio.emit("shuffle_recommended", {}, to=host)
    emit("recommendation_sent", {})


@socketio.on("start_round")
def start_round():

    room_code, room = get_room()

    if room is None:
        emit("error_message", {
            "message": "Você não está em uma sala."
        })
        return

    game = room["game"]

    current_player = player_number(
        room,
        request.sid
    )

    if current_player is None:
        emit("error_message", {
            "message": "Jogador inválido."
        })
        return

    players_connected = sum(
        sid is not None
        for sid in room["players"].values()
    )

    if players_connected < 2:
        emit("error_message", {
            "message": "É necessário ter dois jogadores."
        })
        return

    if current_player != game.current_player:
        emit("error_message", {
            "message": "Não é sua vez."
        })
        return

    if game.phase != "waiting":
        emit("error_message", {
            "message": "A rodada já está em andamento."
        })
        return

    started = game.start_round()

    if not started:
        emit("error_message", {
            "message": "Não foi possível iniciar a rodada."
        })
        return

    room["round_id"] += 1
    if game.timer_seconds is not None:
        room["timer_deadline"] = time.time() + game.timer_seconds

    socketio.emit(
        "round_started",
        {
            "state": public_game_state(room)
        },
        to=room_code
    )

    # Somente o jogador que dará a pista recebe o número.
    emit("secret_number", {
        "number": game.current_number
    })

    if game.timer_seconds is not None:
        socketio.start_background_task(
            emit_round_timeout,
            room_code,
            room["round_id"],
        )


@socketio.on("submit_clue")
def submit_clue(data):

    room_code, room = get_room()

    if room is None:
        emit("error_message", {
            "message": "Você não está em uma sala."
        })
        return

    game = room["game"]

    current_player = player_number(
        room,
        request.sid
    )

    if current_player is None:
        emit("error_message", {
            "message": "Jogador inválido."
        })
        return

    if current_player != game.current_player:
        emit("error_message", {
            "message": "Não é sua vez."
        })
        return

    if game.phase != "clue":
        emit("error_message", {
            "message": "Não é hora de enviar uma pista."
        })
        return

    if not isinstance(data, dict):
        emit("error_message", {
            "message": "Dados inválidos."
        })
        return

    word = data.get("word", "")

    if not isinstance(word, str):
        emit("error_message", {
            "message": "A pista precisa ser um texto."
        })
        return

    word = word.strip()

    if not word:
        emit("error_message", {
            "message": "A pista não pode estar vazia."
        })
        return

    if len(word) > 32:
        emit("error_message", {"message": "A pista deve ter no máximo 32 caracteres."})
        return

    if not game.submit_clue(word):
        emit("error_message", {
            "message": "Pista inválida."
        })
        return

    socketio.emit(
        "clue_submitted",
        {
            "clue": game.current_word,
            "state": public_game_state(room)
        },
        to=room_code
    )


@socketio.on("submit_answer")
def submit_answer(data):

    room_code, room = get_room()

    if room is None:
        emit("error_message", {
            "message": "Você não está em uma sala."
        })
        return

    game = room["game"]

    current_player = player_number(
        room,
        request.sid
    )

    if current_player is None:
        emit("error_message", {
            "message": "Jogador inválido."
        })
        return

    if game.phase in ("win", "lose"):
        emit("error_message", {
            "message": "O jogo já terminou."
        })
        return

    if current_player == game.current_player:
        emit("error_message", {
            "message": "Você deu a pista nesta rodada."
        })
        return

    if game.phase != "guessing":
        emit("error_message", {
            "message": "Não é hora de responder."
        })
        return

    if not isinstance(data, dict):
        emit("error_message", {
            "message": "Dados inválidos."
        })
        return

    chosen_position = data.get("position")

    if (
        not isinstance(chosen_position, int)
        or isinstance(chosen_position, bool)
    ):
        emit("error_message", {
            "message": "Posição inválida."
        })
        return

    if not 0 <= chosen_position <= len(game.elements):
        emit("error_message", {
            "message": "Essa posição não existe."
        })
        return

    secret_number = game.current_number
    clue = game.current_word
    correct_position = game.get_correct_position()

    # --- NOVO: Cálculo do intervalo (mínimo e máximo) ---
    elements = game.elements
    pos = correct_position

    between_min = elements[pos - 1]['number'] if pos > 0 else 0
    between_max = elements[pos]['number'] if pos < len(elements) else 100
    # ----------------------------------------------------

    result = game.submit_answer(
        chosen_position
    )

    game_state = game.phase
    room["timer_deadline"] = None
    room["round_id"] += 1

    socketio.emit(
        "round_result",
        {
            "correct": result,
            "chosen_position": chosen_position,
            "correct_position": correct_position,
            "number": secret_number,
            "clue": clue,
            "between_min": between_min,
            "between_max": between_max,
            "state": public_game_state(room)
        },
        to=room_code
    )

    if game_state in ("win", "lose"):

        socketio.emit(
            "game_over",
            {
                "result": game_state,
                "state": public_game_state(room)
            },
            to=room_code
        )

        return

    socketio.emit(
        "next_round",
        {
            "state": public_game_state(room)
        },
        to=room_code
    )


@socketio.on("restart_game")
def restart_game():
    room_code, room = get_room()

    if room is None:
        emit("error_message", {
            "message": "Você não está em uma sala."
        })
        return

    if any(sid is None for sid in room["players"].values()):
        emit("error_message", {
            "message": "É necessário que os dois jogadores estejam conectados."
        })
        return

    if room["game"].phase not in ("win", "lose"):
        emit("error_message", {
            "message": "A partida ainda não terminou."
        })
        return

    room["game"] = Game(room["mode"])
    room["round_id"] += 1
    room["timer_deadline"] = None

    socketio.emit(
        "room_state",
        public_game_state(room),
        to=room_code,
    )


def token_matches(room, player, supplied):
    expected = room["reconnect_tokens"].get(player)
    return (isinstance(supplied, str) and bool(expected)
            and secrets.compare_digest(supplied.encode(), expected.encode()))


def attach_player(room_code, room, player):
    old_sid = room["players"][player]
    if old_sid is not None and old_sid != request.sid:
        player_rooms.pop(old_sid, None)
        leave_room(room_code, sid=old_sid)
        socketio.emit("session_replaced", {}, to=old_sid)

    room["players"][player] = request.sid
    room["reconnect_deadlines"].pop(player, None)
    player_rooms[request.sid] = room_code
    join_room(room_code)

    emit("room_joined", {
        "room": room_code,
        "player": player,
        "reconnect_token": room["reconnect_tokens"][player],
    })
    socketio.emit("room_state", public_game_state(room), to=room_code)

    # Reenvia o que só existia na tela de quem saiu.
    game = room["game"]
    if game.phase == "clue" and player == game.current_player:
        emit("secret_number", {"number": game.current_number})
    elif game.phase == "guessing":
        emit("clue_submitted", {"clue": game.current_word, "state": public_game_state(room)})


def remove_player_from_room(player_sid):
    room_code = player_rooms.pop(player_sid, None)
    room = rooms.get(room_code)
    if room is None:
        return

    player = player_number(room, player_sid)
    if player is None:
        return

    room["players"][player] = None
    deadline = time.time() + RECONNECT_SECONDS
    room["reconnect_deadlines"][player] = deadline

    socketio.emit("player_disconnected", {"player": player, "seconds": RECONNECT_SECONDS}, to=room_code)
    socketio.start_background_task(close_disconnected_room, room_code, player, deadline)


def close_disconnected_room(room_code, player, deadline):
    socketio.sleep(max(0, deadline - time.time()))

    room = rooms.get(room_code)
    if room is None or room["reconnect_deadlines"].get(player) != deadline:
        return

    socketio.emit("room_closed", {}, to=room_code)
    for sid in room["players"].values():
        if sid is not None:
            player_rooms.pop(sid, None)
    rooms.pop(room_code, None)


@socketio.on("rejoin_room")
def rejoin_room(data):
    def fail(message):
        emit("error_message", {"message": message})
        emit("rejoin_failed", {"message": message})

    if not isinstance(data, dict):
        return fail("Dados inválidos.")

    room_code = data.get("room", "")
    player = data.get("player")
    if (not isinstance(room_code, str) or not isinstance(player, int)
            or isinstance(player, bool) or player not in (1, 2)):
        return fail("Dados de reconexão inválidos.")

    room_code = room_code.strip().upper()
    room = rooms.get(room_code)
    if room is None:
        return fail("A sala expirou.")

    if not token_matches(room, player, data.get("reconnect_token")):
        return fail("Credencial de reconexão inválida.")

    current = player_rooms.get(request.sid)
    if current not in (None, room_code):
        return fail("Você já está em uma partida.")

    occupied = room["players"][player] not in (None, request.sid)
    deadline = room["reconnect_deadlines"].get(player)
    if (occupied and data.get("takeover") is not True) or (deadline is not None and deadline < time.time()):
        return fail("Não foi possível reconectar à sala.")

    attach_player(room_code, room, player)


@socketio.on("leave_room")
def leave_current_room():
    room_code = player_rooms.get(request.sid)

    if room_code is not None:
        leave_room(room_code)
        remove_player_from_room(request.sid)


@socketio.on("disconnect")
def disconnect():
    remove_player_from_room(request.sid)


if __name__ == "__main__":

    socketio.run(
        app,
        host="0.0.0.0",
        port=5000,
        debug=True
    )
