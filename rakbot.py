"""Run one pinned PyRakBR client as an independent child process."""
import json
import math
import os
import re
import secrets
import signal
import subprocess
import sys
import time
from collections import deque
from threading import Lock
from pathlib import Path
from transport_diagnostics import TutorialTransportDiagnostics
from tutorial import finite_point, normalize, slava_interaction_ready, slava_label
from slava import GOALS, SlavaTutorial
from tutorial_routes import TutorialRoutes

ROOT = Path(__file__).resolve().parent
DATA = ROOT / ".bbot"
ENGINE = ROOT / "vendor" / "PyRakBR"


def prepare_engine():
    if not (ENGINE / "bot.py").is_file():
        raise FileNotFoundError("Не найден встроенный движок vendor/PyRakBR")
    DATA.mkdir(mode=0o700, exist_ok=True)
    return ENGINE


def profile_path(ip, port, nick):
    return DATA / "profiles" / f"{ip}_{port}_{nick}" / "account.json"


def random_nick(ip, port, used):
    names = ("Alex", "Mark", "Daniel", "Roman", "Max", "Ivan", "Anton", "Artem", "Leon", "David")
    while True:
        surname = "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(8)).capitalize()
        nick = f"{secrets.choice(names)}_{surname}"
        if nick.casefold() not in used and not profile_path(ip, port, nick).exists():
            return nick


def get_profile(ip, port, nick, password=None):
    path = profile_path(ip, port, nick)
    folder = path.parent
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if password is not None or not path.exists():
        if password is None:
            password = str(100000 + secrets.randbelow(900000))
        tmp = path.with_suffix(".tmp")
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump({"ip": ip, "port": port, "nick": nick, "password": password}, f)
        tmp.replace(path)
    return path


def launch(ip, port, nick, mode, password=None, proxy=None, tutorial=False):
    engine = prepare_engine()
    profile = get_profile(ip, port, nick, password)
    status = profile.with_name("status.json")
    status.unlink(missing_ok=True)
    status.with_name("state.json").unlink(missing_ok=True)
    status.with_name("spawn_request.json").unlink(missing_ok=True)
    status.with_name("control_request.json").unlink(missing_ok=True)
    env = {k: v for k, v in os.environ.items() if k not in {"BOT_TOKEN", "BOT_OWNER_ID", "BOT_PROXY", "_BBOT_WORKER_PROXY"}}
    if proxy:
        env["_BBOT_WORKER_PROXY"] = proxy
    process = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), str(profile), mode, "tutorial" if tutorial else "skip"],
        cwd=engine, env=env, stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return process, status


def slava_dialog_allows_interaction(dialog):
    """Accept only the observed empty ID-0/style-0 snapshot for this task."""
    if dialog is None:
        return True
    if not isinstance(dialog, dict):
        return False
    if dialog.get("dialog_id") in (None, -1, 65535):
        return True
    return (dialog.get("dialog_id") == 0 and dialog.get("dialog_style") == 0
            and all(isinstance(dialog.get(field), str) and not dialog[field].strip()
                    for field in ("dialog_title", "dialog_info", "dialog_button1", "dialog_button2")))


def slava_interaction_diagnostics(task, character, icons, labels, frozen, stage, attempted, npc_pending, checkpoint=None):
    """Report readiness from the latest snapshot without changing the action."""
    if normalize(task) != "подойти к дяде славе" or not character:
        return None
    dialog = character.get("dialog") or {}
    dialog_id = dialog.get("dialog_id")
    checks = {
        "npc_pending": not npc_pending,
        "stage": stage in ("waiting_checkpoint", "walk_started"),
        "frozen": frozen is not True,
        "sync": character.get("sync") == "onfoot",
        "target": character.get("target") is None,
        "already_attempted": not attempted,
        "dialog_id": slava_dialog_allows_interaction(dialog),
        "npc_distance_or_label": slava_interaction_ready(task, icons, labels, character.get("position"), checkpoint),
    }
    return {
        "stage": stage,
        "attempted": attempted,
        "blocked_by": [key for key, passed in checks.items() if not passed],
        "saved_dialog": {
            "id": dialog_id,
            "style": dialog.get("dialog_style"),
            "has_title": bool(str(dialog.get("dialog_title") or "").strip()),
            "has_text": bool(str(dialog.get("dialog_info") or "").strip()),
            "has_button1": bool(str(dialog.get("dialog_button1") or "").strip()),
            "has_button2": bool(str(dialog.get("dialog_button2") or "").strip()),
            "actual_open": "unknown",
            "blocks_tutorial": not checks["dialog_id"],
        },
    }


def is_tutorial_confirmation(dialog):
    if not isinstance(dialog, dict) or dialog.get("dialog_id") in (None, -1, 65535):
        return False

    def normalize(value):
        return " ".join(re.sub(r"\{[0-9A-Fa-f]{6,8}\}", "", str(value or "")).casefold().split())

    return (
        normalize(dialog.get("dialog_title")) == "прекратить обучение?"
        and normalize(dialog.get("dialog_button1")) == "прекратить"
        and normalize(dialog.get("dialog_button2")) == "вернуться в обучение"
        and "прекратить обучение" in normalize(dialog.get("dialog_info"))
    )


def saved_stage(path):
    """Only disambiguate a goal that the server actually sends on re-entry."""
    try:
        stage = int(path.read_text(encoding="ascii"))
    except (OSError, ValueError):
        return 0
    return stage if 1 <= stage <= len(GOALS) else 0


def worker(profile, mode, tutorial=False):
    sys.path.insert(0, str(ENGINE))
    from bot import Bot
    from core import logger
    from logic.json_ui import JsonUIConfig
    from logic.registration import RegistrationConfig
    from logic.events import emitter
    from samp.interfaces import InterfaceID, build_json_packet
    from samp.packets import PacketBuilder
    from samp.parsers import RPC_PARSERS
    from samp.sync import PlayerSyncScheduler

    # Console output is discarded by the parent; keep structured diagnostics instead.
    logger.configure(info=False, debug=False, packet=False, event=False,
                     chat=False, dialog=False, gametext=False)

    class HeadlessBot(Bot):
        def _start_window_title_updater(self):
            pass

    account = json.loads(profile.read_text())
    proxy = os.environ.pop("_BBOT_WORKER_PROXY", None)
    status = profile.with_name("status.json")
    stopping = False
    bot = None
    request = status.with_name("spawn_request.json")
    control_request = status.with_name("control_request.json")
    events = deque(maxlen=12)
    lock = Lock()
    report_lock = Lock()
    spawn_options = None
    spawn_queued = False
    spawn_choice_sent = False
    server_position = None
    auth_block = None
    network_failure = None
    last_failure = None
    screen = {}
    buttons = {}
    textdraws = {}
    recent_text = deque(maxlen=30)
    unknown_ui = deque(maxlen=15)
    interface_events = deque(maxlen=20)
    interaction_events = deque(maxlen=20)
    unknown_rpcs = {}
    tutorial_seen = False
    tutorial_quest_active = False
    tutorial_skip_attempted = False
    tutorial_skip_error = False
    tutorial_confirmation_attempted = False
    tutorial_confirmation_sent = False
    tutorial_task = None
    world_seen = False
    tutorial_events = deque(maxlen=128)
    tutorial_trace = deque(maxlen=80)
    transport_diagnostics = TutorialTransportDiagnostics()
    npc_keys = set()
    answered_dialog = None
    frozen = None
    checkpoint = None
    race_checkpoint = None
    map_icons = {}
    nearby_labels = []
    nearby_pickups = []
    pickup_scan = None
    next_label_scan = 0.0
    inventory = None
    players_view = None
    control_result = None
    character = None

    def clean(value):
        value = str(value or "").replace(account["password"], "[скрыто]")
        if proxy:
            value = value.replace(proxy, "[прокси скрыт]")
        return value[:1800]

    def tutorial_log(message):
        with lock:
            tutorial_trace.append(clean(message)[:400])

    def interact(api):
        transport_diagnostics.mark("interaction", "requested_at")
        transport_diagnostics.mark("interaction", "connected_at_request", api.session.connected)
        api.pickup_interact(18)
        transport_diagnostics.mark("interaction", "api_returned_at")

    routes = TutorialRoutes(tutorial_log) if tutorial else None
    driver = SlavaTutorial(routes, tutorial_log, interact) if tutorial else None
    stage_path = profile.with_name("tutorial_stage.txt")
    if tutorial and mode == "existing":
        driver.resume_hint = saved_stage(stage_path)

    def set_screen(key, text, choices=()):
        with lock:
            screen[key] = clean(text)
            buttons[key] = [clean(choice) for choice in choices if choice][:50]

    def strings(value, depth=0):
        if depth > 4:
            return []
        if isinstance(value, str):
            return [clean(value)] if value.strip() else []
        if isinstance(value, dict):
            result = []
            for key, item in list(value.items())[:30]:
                if str(key).lower() not in {"password", "pass", "token", "email", "secret", "auth"}:
                    result.extend(strings(item, depth + 1))
            return result[:20]
        if isinstance(value, list):
            return [text for item in value[:20] for text in strings(item, depth + 1)][:20]
        return []

    @emitter.on("onShowChat", sync=True)
    def on_chat(api, message):
        with lock:
            recent_text.append("Чат: " + clean(message))

    @emitter.on("OnGameText", sync=True)
    def on_game_text(api, style, duration, text):
        with lock:
            recent_text.append("GameText: " + clean(text))

    @emitter.on("onShowDialog", sync=True)
    def on_dialog(api, dialog_id, style, title, info, button1, button2):
        if tutorial:
            updated = (api.GetDialog() or {}).get("updated_at")
            with lock:
                tutorial_events.append(("dialog", (dialog_id, style, title, info, updated)))
        set_screen("Диалог", f"{title or ''}\n{info or ''}", (button1, button2))

    @emitter.on("OnShowTextDraw", sync=True)
    def on_textdraw(api, textdraw_id, info):
        with lock:
            textdraws[textdraw_id] = (clean(info.get("text")), bool(info.get("selectable")))

    @emitter.on("OnTextDrawSetString", sync=True)
    def on_textdraw_update(api, textdraw_id, text):
        with lock:
            if textdraw_id in textdraws:
                textdraws[textdraw_id] = (clean(text), textdraws[textdraw_id][1])

    @emitter.on("onHideTextDraw", sync=True)
    def on_textdraw_hide(api, textdraw_id):
        with lock:
            textdraws.pop(textdraw_id, None)

    @emitter.on("onNpcDialog", sync=True)
    def on_npc(api, name, text, model, choices):
        labels = [f"{item.get('text') or '(без названия)'} (ID {item.get('key')})"
                  for item in choices if isinstance(item, dict)]
        set_screen("NPC", f"{name}\n{text}", labels)
        with lock:
            npc_keys.clear()
            npc_keys.update(item["key"] for item in choices if isinstance(item, dict) and type(item.get("key")) is int)
            if tutorial:
                tutorial_trace.append(clean("NPC: " + str(name) + " | " + " | ".join(labels))[:400])

    @emitter.on("onDialogNPC", sync=True)
    def on_npc_line(api, duration, text, origin):
        set_screen("Реплика NPC", text)

    @emitter.on("onNotification", sync=True)
    def on_notification(api, text, button, has_button):
        set_screen("Уведомление", text, (button,) if has_button else ())

    @emitter.on("onCallNotification", sync=True)
    def on_call_notification(api, header, text, button, notification_type):
        set_screen("Боковое уведомление", f"{header}\n{text}", (button,))

    @emitter.on("OnFreeze", sync=True)
    def on_freeze(api, value):
        nonlocal frozen
        with lock:
            frozen = bool(value)

    @emitter.on("OnSetCheckpoint", sync=True)
    def on_checkpoint(api, x, y, z, radius):
        nonlocal checkpoint
        with lock:
            checkpoint = [x, y, z, radius]
            if tutorial:
                tutorial_trace.append(f"Checkpoint: {checkpoint}")

    @emitter.on("OnSetInterior", sync=True)
    def on_interior(api, interior_id):
        if tutorial:
            with lock:
                tutorial_events.append(("interior", (interior_id,)))

    @emitter.on("OnDisableCheckpoint", sync=True)
    def on_checkpoint_off(api):
        nonlocal checkpoint
        with lock:
            checkpoint = None

    @emitter.on("OnSetRaceCheckpoint", sync=True)
    def on_race_checkpoint(api, checkpoint_type, position, next_position, radius):
        nonlocal race_checkpoint
        with lock:
            race_checkpoint = {"type": checkpoint_type, "position": list(position),
                               "next": list(next_position), "radius": radius}
            if tutorial:
                tutorial_trace.append(f"RaceCheckpoint: {race_checkpoint}")

    @emitter.on("OnDisableRaceCheckpoint", sync=True)
    def on_race_checkpoint_off(api):
        nonlocal race_checkpoint
        with lock:
            race_checkpoint = None

    @emitter.on("onSetMapIcon", sync=True)
    def on_map_icon(api, icon_id, xyz, marker_type, style):
        with lock:
            marker = {"position": list(xyz), "type": marker_type, "style": style}
            if tutorial and map_icons.get(icon_id) != marker:
                tutorial_trace.append(f"MapIcon {icon_id}: {marker}")
            map_icons[icon_id] = marker

    @emitter.on("onRemoveMapIcon", sync=True)
    def on_map_icon_off(api, icon_id):
        with lock:
            map_icons.pop(icon_id, None)

    @emitter.on("OnOpenInventory", sync=True)
    def on_inventory(api, items, skin):
        nonlocal inventory
        with lock:
            inventory = clean(json.dumps(items, ensure_ascii=False))

    @emitter.on("OnCoordMoveEnd", sync=True)
    def on_move_end(api, movement, state):
        with lock:
            note("Движение завершено: " + clean(state))
            if tutorial:
                tutorial_trace.append("Движение завершено: " + clean(state))

    @emitter.on("onQuestTask", sync=True)
    def on_quest(api, text):
        nonlocal tutorial_seen, tutorial_quest_active, tutorial_task
        if not normalize(text):
            return
        set_screen("Задание", text)
        with lock:
            task = clean(text)
            if tutorial and normalize(task) != normalize(tutorial_task):
                tutorial_trace.append("Задание: " + task)
                npc_keys.clear()
            tutorial_task = task
            tutorial_quest_active = normalize(text) == "подойти к дяде славе"
            if tutorial_quest_active:
                tutorial_seen = True

    def safe_interface_value(value, depth=0):
        if depth > 12:
            return "[ограничение вложенности]"
        if isinstance(value, dict):
            return {
                str(key).replace(account["password"], "[скрыто]"): (
                    "[скрыто]" if str(key).casefold() in
                    {"password", "pass", "token", "email", "secret", "auth", "authorization", "pwd", "p"}
                    else safe_interface_value(item, depth + 1)
                )
                for key, item in list(value.items())[:100]
            }
        if isinstance(value, list):
            return [safe_interface_value(item, depth + 1) for item in value[:100]]
        if isinstance(value, str):
            return value.replace(account["password"], "[скрыто]")[:1800]
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if str(value) == account["password"]:
                return "[скрыто]"
        return value

    shop_trace_until = 0.0
    shop_trace_ids = set()

    @emitter.on("onReceiveRPC", sync=True)
    def on_rpc(api, rpc_id, payload):
        if not tutorial or type(rpc_id) is not int:
            return
        if time.monotonic() < shop_trace_until:
            with lock:
                # Only retain metadata, never arbitrary bytes from server messages.
                if rpc_id not in shop_trace_ids and len(shop_trace_ids) < 12:
                    shop_trace_ids.add(rpc_id)
                    tutorial_trace.append(f"После покупки получен RPC {rpc_id}, {len(payload)} байт")
        if rpc_id in RPC_PARSERS:
            return
        with lock:
            size = len(payload)
            key = (rpc_id, size)
            if key not in unknown_rpcs:
                if len(unknown_rpcs) >= 30:
                    unknown_rpcs.pop(next(iter(unknown_rpcs)))
                unknown_rpcs[key] = {"id": rpc_id, "bytes": size, "count": 0}
            item = unknown_rpcs[key]
            item["count"] += 1
            item["last"] = time.strftime("%H:%M:%S", time.gmtime())

    @emitter.on("onSendJSON", key=InterfaceID.CINEMATIC, sync=True)
    def on_cinematic_stop_queued(api, interface_id, data):
        if tutorial and data == {"t": 1}:
            transport_diagnostics.mark("cinematic_stop", "queued_at")

    @emitter.on("onSendJSON", key=InterfaceID.DIALOG_MENU, sync=True)
    def on_dialog_answer(api, interface_id, data):
        nonlocal answered_dialog, shop_trace_until
        # PyRakBR caches the last dialog even after the response is sent.
        if tutorial and "r" in data:
            answered_dialog = (api.GetDialog() or {}).get("updated_at")
            if driver.stage in (8, 18) and data.get("r") == 1:
                with lock:
                    shop_trace_ids.clear()
                    shop_trace_until = time.monotonic() + 4

    @emitter.on("onReceiveJSON", sync=True)
    def on_ui(api, interface_id, data):
        nonlocal tutorial_quest_active, tutorial_task, answered_dialog
        if interface_id == InterfaceID.AUTH or not isinstance(data, dict):
            return
        # PyRakBR emits onQuestTask only for a newly opened HUD. Updates can
        # also carry a new main quest without an open flag.
        if (tutorial and interface_id == InterfaceID.QUEST_TASK and data.get("o") != 1
                and data.get("c") != 1 and isinstance(data.get("mq"), str)):
            on_quest(api, data["mq"])
        if tutorial and interface_id == InterfaceID.CINEMATIC:
            transport_diagnostics.cinematic_update({"o": data.get("o"), "c": data.get("c"),
                                                    "ur": clean(data.get("ur"))})
        names = {InterfaceID.NPC_DIALOG: "NPC", InterfaceID.DIALOG_NPC: "Реплика NPC",
                 InterfaceID.NOTIFICATION: "Уведомление", InterfaceID.CALL_NOTIFICATION: "Боковое уведомление",
                 InterfaceID.QUEST_TASK: "Задание", InterfaceID.CINEMATIC: "Катсцена",
                 InterfaceID.DIALOG_MENU: "Диалог", InterfaceID.SHOP_FOOD: "Меню еды",
                 InterfaceID.REWARD: "Награды"}
        with lock:
            if tutorial and interface_id in (2, 3, 10, 13, 28, 31, 33, 39, 63, 65, 73, 76, 87, 114, 127, 128):
                tutorial_events.append(("ui", (interface_id, data)))
            if interface_id in (InterfaceID.QUEST_TASK, InterfaceID.CINEMATIC,
                                InterfaceID.DIALOG_MENU, InterfaceID.NPC_DIALOG,
                                InterfaceID.DIALOG_NPC) or (tutorial and interface_id in (InterfaceID.SHOP_FOOD, InterfaceID.REWARD,
                                                                                         InterfaceID.NOTIFICATION, InterfaceID.CALL_NOTIFICATION)):
                payload = json.dumps(safe_interface_value(data), ensure_ascii=False, separators=(",", ":"))
                if len(payload) > 2400:
                    payload = payload[:2400] + " … [сокращено]"
                event = {"id": interface_id, "name": names[interface_id], "json": payload}
                if not interface_events or any(interface_events[-1][key] != value for key, value in event.items()):
                    event["time"] = time.strftime("%H:%M:%S", time.gmtime())
                    interface_events.append(event)
            # Preserve structural diagnostics for unrecognized interfaces separately.
            # Do not log arbitrary values: unknown payloads may contain private data.
            if tutorial and tutorial_quest_active and interface_id not in names:
                keys = [clean(key)[:40] for key in list(data)[:30]]
                flags = {key: data[key] for key in ("o", "c", "t")
                         if type(data.get(key)) in (int, bool) and data[key] in range(256)
                         and str(data[key]) != account["password"]}
                summary = {"keys": keys, "flags": flags}
                event = {"id": interface_id, "name": "Неизвестный интерфейс (структура)",
                         "json": json.dumps(summary, ensure_ascii=False, separators=(",", ":"))}
                if not interaction_events or any(interaction_events[-1][key] != value for key, value in event.items()):
                    event["time"] = time.strftime("%H:%M:%S", time.gmtime())
                    interaction_events.append(event)
            if data.get("c") == 1 and data.get("o") != 1 and interface_id in names:
                if interface_id == InterfaceID.DIALOG_MENU:
                    answered_dialog = (api.GetDialog() or {}).get("updated_at")
                if interface_id == InterfaceID.QUEST_TASK:
                    tutorial_quest_active = False
                    tutorial_task = None
                if interface_id == InterfaceID.NPC_DIALOG:
                    npc_keys.clear()
                screen.pop(names[interface_id], None)
                buttons.pop(names[interface_id], None)
            if interface_id not in names or interface_id in (InterfaceID.CINEMATIC, InterfaceID.DIALOG_MENU):
                values = strings(data)
                if values:
                    unknown_ui.append(f"Интерфейс {interface_id}: " + " | ".join(values)[:1800])

    def note(message):
        events.append(message)

    def record_failure(code, stage, reason):
        nonlocal network_failure, last_failure
        with lock:
            network_failure = code
            last_failure = {"code": code, "stage": clean(stage), "reason": clean(reason)}
            note(f"{code}: {last_failure['stage']} — {last_failure['reason']}")

    @emitter.on("onHandshakeFailed", sync=True)
    def on_handshake_failed(api, stage, reason, ip, port):
        if stage == "transport":
            code = "transport_error"
            if proxy:
                reason = "Ошибка транспорта при подключении через прокси"
        elif stage == "invalid_password":
            code = "connection_rejected"
        elif str(reason).lower().startswith("no "):
            code = "handshake_timeout"
        else:
            code = "connection_failed"
        record_failure(code, stage, reason)

    @emitter.on("onKick", sync=True)
    def on_kick(api, reason_code):
        reasons = {1: "Несовместимая версия", 2: "Ник уже подключён",
                   3: "Несовместимая версия мода", 4: "Нет свободных слотов"}
        record_failure("connection_rejected", "CONNECTION_REJECTED",
                       f"{reason_code}: {reasons.get(reason_code, 'Неизвестный код отказа')}")

    @emitter.on("onServerTimeout", sync=True)
    def on_server_timeout(api, elapsed, timeout):
        record_failure("server_timeout", "receive", f"Нет пакетов {elapsed:.1f} с (лимит {timeout:.1f} с)")

    @emitter.on("onconnect", sync=True)
    def on_connected(api):
        nonlocal network_failure, world_seen
        with lock:
            network_failure = None
            world_seen = False
            note("INIT_GAME получен: сетевое соединение установлено")

    @emitter.on("onReceiveJSON", key=InterfaceID.SPAWN_SELECT, sync=True)
    def on_spawn_menu(api, interface_id, data):
        nonlocal spawn_options, spawn_choice_sent
        if not isinstance(data, dict):
            return
        with lock:
            if data.get("c") == 1:
                spawn_options = None
                spawn_choice_sent = False
                note("Меню спавна закрыто сервером")
            elif isinstance(data.get("m"), list):
                if data["m"] != spawn_options:
                    spawn_choice_sent = False
                spawn_options = data["m"]
                note("Получено меню выбора спавна")

    @emitter.on("onSpawn", sync=True)
    def on_spawn(api):
        nonlocal spawn_queued, spawn_options
        with lock:
            spawn_queued = True
            spawn_options = None
            note("Движок отправил RPC_SPAWN и запустил синхронизацию")

    @emitter.on("OnSetPosition", sync=True)
    def on_position(api, x, y, z):
        nonlocal server_position
        with lock:
            server_position = [x, y, z]
            note("Сервер прислал координаты")

    @emitter.on("onRegistrationState", sync=True)
    def on_registration(api, state):
        with lock:
            note("Авторизация: " + str(state))

    @emitter.on("onServerQueue", sync=True)
    def on_server_queue(api, position):
        # connect() can still be waiting for INIT_GAME on the worker thread.
        report("idle" if position == 0 else "connecting")

    @emitter.on("onCinematic", sync=True)
    def on_cinematic(api, name):
        nonlocal tutorial_seen
        with lock:
            if str(name).casefold().startswith("cin_ftue"):
                tutorial_seen = True
            screen["Катсцена"] = clean(name) or "(без названия)"
            note("Получена катсцена")

    @emitter.on("disconnect", sync=True)
    def on_disconnect(api):
        nonlocal answered_dialog, shop_trace_until
        nonlocal spawn_options, spawn_queued, spawn_choice_sent, server_position, network_failure, last_failure
        nonlocal tutorial_seen, tutorial_quest_active, tutorial_skip_attempted, tutorial_skip_error
        nonlocal tutorial_confirmation_attempted, tutorial_confirmation_sent
        nonlocal tutorial_task
        nonlocal frozen, checkpoint, inventory, character, control_result, players_view
        nonlocal race_checkpoint, nearby_labels, nearby_pickups, pickup_scan, next_label_scan, world_seen
        with lock:
            world_seen = False
            answered_dialog = None
            shop_trace_until = 0.0
            shop_trace_ids.clear()
            frozen = checkpoint = inventory = character = control_result = players_view = None
            race_checkpoint = None
            map_icons.clear()
            nearby_labels = []
            nearby_pickups = []
            pickup_scan = None
            next_label_scan = 0.0
            npc_keys.clear()
            tutorial_seen = False
            tutorial_quest_active = False
            tutorial_skip_attempted = False
            tutorial_skip_error = False
            tutorial_confirmation_attempted = False
            tutorial_confirmation_sent = False
            tutorial_task = None
            transport_diagnostics.clear()
            if tutorial:
                routes.reset()
                tutorial_events.clear()
                tutorial_events.append(("reset", ()))
            if network_failure is None:
                network_failure = "disconnected"
                last_failure = {"code": "disconnected", "stage": "receive",
                                "reason": "Получено уведомление сервера об отключении"}
            spawn_options = None
            spawn_queued = False
            spawn_choice_sent = False
            server_position = None
            screen.clear()
            buttons.clear()
            textdraws.clear()
            recent_text.clear()
            unknown_ui.clear()
            note("Соединение закрыто")

    def stop(signum, frame):
        nonlocal stopping
        stopping = True
        if bot is not None:
            bot.session.cancel_connect()

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    def process_tutorial_events(api):
        # The network thread emits both onQuestTask and onReceiveJSON. Consume
        # only the latter for decisions, preserving order with RPC dialogs.
        with lock:
            pending = list(tutorial_events)
            tutorial_events.clear()
        previous_stage = driver.stage
        for kind, args in pending:
            if kind == "reset":
                driver.reset()
                driver.resume_hint = saved_stage(stage_path)
            elif kind == "interior":
                routes.interior_changed(*args)
            elif kind == "dialog":
                driver.dialog(*args)
            else:
                previous = driver.progress
                driver.ui(api, *args)
                if driver.progress != previous and driver.progress:
                    temp = stage_path.with_suffix(".tmp")
                    try:
                        temp.write_text(str(driver.progress), encoding="ascii")
                        temp.replace(stage_path)
                    except OSError:
                        tutorial_log("Не удалось сохранить номер этапа для следующего входа")
        # A server can send the shop dialog just before the objective changes.
        # Only reconsider the current, unanswered snapshot in that case.
        if driver.stage != previous_stage and driver.stage in (8, 18) and "dialog" not in driver.pending:
            current = api.GetDialog() or {}
            if current.get("updated_at") != answered_dialog and current.get("dialog_title"):
                driver.dialog(current.get("dialog_id"), current.get("dialog_style"), current["dialog_title"],
                              current.get("dialog_info", ""), current.get("updated_at"))

    def prepare_story(api, auth_state):
        nonlocal spawn_choice_sent
        if auth_state not in ("authenticated", "submitted") or not api.session.connected:
            return False
        with lock:
            menu = spawn_options
            offered = [v for v in menu or [] if type(v) is int and 0 <= v < 10**9]
            select = bool(offered) and not spawn_choice_sent and not (driver.paused or driver.manual)
            if select:
                spawn_choice_sent = True
            position = server_position
        if select:
            if api.select_spawn(offered[0]):
                tutorial_log(f"Выбран предложенный сервером спавн {offered[0]}")
            else:
                tutorial_log("Не удалось выбрать спавн. Доступен выбор в статусе")
        if menu is not None:
            return False
        # Direct spawns can deliver a position and quest without a separate
        # REQUEST_SPAWN RPC. MoveToCoord needs the native sync clock running.
        if (driver.stage and not api.session.sync.enabled and finite_point(position)
                and any(position) and api.session.server_info.spawn_response is None
                and not (driver.paused or driver.manual)):
            api.session.sync.start()
            tutorial_log("Получены задание и координаты, запущена синхронизация движения")
        return True

    def execute_control(api, auth_state):
        nonlocal control_result, players_view
        if not control_request.exists():
            return
        try:
            job = json.loads(control_request.read_text())
        except (OSError, ValueError):
            return
        finally:
            control_request.unlink(missing_ok=True)
        try:
            if time.time() - job["time"] > 15:
                raise ValueError("Запрос устарел")
            if auth_state not in ("authenticated", "submitted"):
                raise ValueError("Авторизация ещё не завершена")
            action = job["action"]
            value = job.get("value")
            stopped_walk = False
            if action in ("tutorial_pickup", "tutorial_interact"):
                if not tutorial or driver.stage != value:
                    raise ValueError("Этап обучения изменился")
                dialog = api.GetDialog()
                if frozen or npc_keys or (not slava_dialog_allows_interaction(dialog)
                                          and dialog.get("updated_at") != answered_dialog):
                    raise ValueError("Управление заблокировано или уже открыт диалог")
            if tutorial and action not in ("scheduled_chat", "players"):
                stopped_walk = driver.control(api, action)
            if tutorial and action in ("tutorial_pause", "tutorial_resume"):
                result = "Обучение приостановлено" if driver.paused else "Обучение продолжено"
            elif tutorial and action in ("tutorial_pickup", "tutorial_interact"):
                result = "Взаимодействие по заданию передано движку"
            elif action in ("chat", "scheduled_chat"):
                if not isinstance(value, str) or not value.strip() or len(value.encode("utf-8")) > 240:
                    raise ValueError("Некорректный текст")
                if action == "scheduled_chat":
                    with lock:
                        confirmed = auth_state == "authenticated" or (auth_state == "submitted" and world_seen)
                    if not confirmed or value.lstrip().startswith("/"):
                        raise ValueError("Автотекст недоступен: нужен подтверждённый вход и обычный текст")
                api.sendchat(value)
                result = "Автотекст передан движку" if action == "scheduled_chat" else "Сообщение передано движку"
            elif action == "walk":
                if not isinstance(value, list) or len(value) != 3 or not all(type(v) in (float, int) and math.isfinite(v) for v in value):
                    raise ValueError("Некорректные координаты")
                with lock:
                    blocked = frozen
                if blocked is True:
                    raise ValueError("Сервер заблокировал управление")
                if api.getbotsyncstate() != "onfoot":
                    raise ValueError("Персонаж не пешком")
                movement_id = api.MoveToCoord(*value, mode="walk", stop_on_dialog=True)
                result = f"Движение запущено: ID {movement_id}"
            elif action == "halt":
                result = "Движение остановлено" if stopped_walk or api.StopMoveToCoord() else "Нет активного движения"
            elif action == "players":
                names = api.getallplayers()
                nearby = api.getplayers()
                with lock:
                    players_view = clean(f"Известно игроков: {len(names)}. В зоне стрима: {len(nearby)}.\n"
                                         + "\n".join(f"{pid}: {player.name}" for pid, player in list(nearby.items())[:30]))
                result = "Список игроков обновлён"
            elif action == "inventory":
                if not api.open_inventory():
                    raise ValueError("Инвентарь не запрошен")
                result = "Инвентарь запрошен; обновите просмотр"
            elif action == "npc":
                with lock:
                    offered = type(value) is int and value in npc_keys
                if not offered:
                    raise ValueError("NPC не предлагает эту кнопку")
                api.send_npc_dialog_response(value)
                result = "Ответ NPC передан движку"
            elif action == "textdraw":
                with lock:
                    offered = type(value) is int and value in textdraws and textdraws[value][1]
                if not offered:
                    raise ValueError("TextDraw не доступен для выбора")
                api.sendClickTextdraw(value)
                result = "Нажатие передано движку"
            elif action == "dialog":
                dialog = api.GetDialog()
                if not dialog or dialog.get("dialog_id") in (None, -1, 65535) or dialog.get("dialog_id") != job.get("dialog_id") or dialog.get("updated_at") != job.get("dialog_updated"):
                    raise ValueError("Диалог изменился или закрыт")
                style = dialog.get("dialog_style")
                if value == -1:
                    sent = api.SendDialogResponse(r=0, i="")
                elif style in (2, 4, 5) and type(value) is int and value >= 0:
                    sent = api.SendDialogResponse(r=1, l=value)
                elif style == 0 and value == 0:
                    sent = api.SendDialogResponse(r=1, i="")
                else:
                    raise ValueError("Этот тип ответа не поддержан")
                result = "Ответ диалогу передан движку" if sent else "Ответ не отправлен"
            else:
                raise ValueError("Неизвестное действие")
        except Exception as exc:
            result = "Действие не выполнено: " + (str(exc) if isinstance(exc, ValueError) else type(exc).__name__)
        with lock:
            control_result = clean(result)
            note(control_result)

    last_report = None
    last_state = None
    last_snapshot_at = 0.0
    last_progress = None
    state_path = status.with_name("state.json")

    def report(state):
        with report_lock:
            write_report(state)

    def write_report(state):
        nonlocal last_report, last_state, last_snapshot_at, last_progress, world_seen
        now = time.monotonic()
        queue_position = (bot.session.server_queue_position
                          if bot is not None and bot.session.connected and state in ("connecting", "idle") else None)
        if queue_position:
            state = "server_queue"
        with lock:
            if state in ("authenticated", "submitted") and server_position is not None and tutorial_task:
                world_seen = True
            in_world = state in ("authenticated", "submitted") and world_seen
        summary = (state, in_world, queue_position)
        progress = (driver.stage, driver.manual, driver.paused, driver.complete) if tutorial else None
        changed = summary != last_state
        if changed:
            state_tmp = state_path.with_suffix(".tmp")
            state_info = {"state": state, "in_world": in_world}
            if queue_position is not None:
                state_info["server_queue_position"] = queue_position
            state_tmp.write_text(json.dumps(state_info, separators=(",", ":")))
            state_tmp.replace(state_path)
            last_state = summary
        elif progress == last_progress and now - last_snapshot_at < 3.0:
            return
        last_progress = progress
        last_snapshot_at = now
        tmp = status.with_suffix(".tmp")
        with lock:
            details = {"state": state, "in_world": in_world, "failure": last_failure, "spawn_options": spawn_options,
                       "server_queue_position": queue_position,
                       "tutorial_task": tutorial_task if tutorial else None,
                       "tutorial_trace": list(tutorial_trace) if tutorial else [],
                       "tutorial_transport": transport_diagnostics.snapshot() if tutorial else None,
                       "tutorial_interaction_check": slava_interaction_diagnostics(
                           tutorial_task, character, map_icons, nearby_labels, frozen, driver.move.state,
                           driver.move.attempted, bool(npc_keys), checkpoint
                       ) if tutorial else None,
                       "tutorial_stage": driver.stage if tutorial else None,
                       "tutorial_paused": (driver.paused or driver.manual) if tutorial else False,
                       "tutorial_action": clean(driver.last_action) if tutorial else None,
                       "tutorial_waiting": clean(driver.waiting) if tutorial else None,
                       "tutorial": (driver.state if tutorial else
                                    "skip_error" if tutorial_skip_error else
                                    "confirmation_sent" if tutorial_confirmation_sent else
                                    "confirmation_failed" if tutorial_confirmation_attempted else
                                    "skip_attempted" if tutorial_skip_attempted else "waiting_quest")
                                   if tutorial or (mode == "auto" and tutorial_seen) else None,
                       "spawn_queued": spawn_queued, "position": server_position,
                       "events": list(events),
                       "character": character, "frozen": frozen, "checkpoint": checkpoint,
                       "race_checkpoint": race_checkpoint, "map_icons": dict(list(map_icons.items())[:30]),
                       "nearby_labels": nearby_labels, "nearby_pickups": nearby_pickups,
                       "pickup_scan": pickup_scan,
                       "inventory": inventory, "players_view": players_view, "control_result": control_result,
                       "interface_events": list(interface_events),
                       "interaction_events": list(interaction_events),
                       "unknown_rpcs": list(unknown_rpcs.values()),
                       "screen_text": [f"{key}: {value}" for key, value in screen.items() if value]
                           + [f"TextDraw {key}: {value[0]}" for key, value in list(textdraws.items())[:100] if value[0]]
                           + list(recent_text) + list(unknown_ui),
                       "screen_buttons": [f"{key}: {label}" for key, labels in buttons.items() for label in labels]
                           + [f"TextDraw {key}: {value[0] or '(без названия)'}" for key, value in list(textdraws.items())[:100] if value[1]]
                           + [f"Спавн: {item}" for item in (spawn_options or [])[:50] if type(item) is int]}
        payload = json.dumps(details, ensure_ascii=False, separators=(",", ":"))
        if payload == last_report:
            return
        tmp.write_text(payload)
        tmp.replace(status)
        last_report = payload

    try:
        report("connecting")
        try:
            bot = HeadlessBot(
                account["ip"], account["port"], account["nick"],
                sync_scheduler=routes.scheduler(PlayerSyncScheduler) if tutorial else PlayerSyncScheduler(), fps=50,
                proxy_address=proxy,
                json_ui=JsonUIConfig(console_output=False, auto_close_cinematic=not tutorial),
                registration=RegistrationConfig(
                    enabled=True, auto_login=(mode == "existing"), password=account["password"]
                ),
            )
        except Exception:
            if not proxy:
                raise
            record_failure("transport_error", "proxy", "Не удалось настроить SOCKS5-прокси с UDP")
            report("transport_error")
            return 1
        if tutorial:
            transport_diagnostics.attach(bot.session.protocol, {
                PacketBuilder.rpc_build("picked_up_interact", 18): "interaction",
                build_json_packet(InterfaceID.CINEMATIC, {"t": 1}): "cinematic_stop",
            })
        original_handle = bot.session.registration.handle

        def handle_auth(packet):
            nonlocal auth_block
            if packet.get("interface_id") == InterfaceID.AUTH:
                payload = packet.get("json")
                if isinstance(payload, dict):
                    if mode == "existing" and (
                        (payload.get("o") == 1 and payload.get("r") == 0)
                        or (payload.get("t") == 3 and bot.session.registration.status()["pending"] == "login")
                    ):
                        auth_block = "registration_required"
                        return
                    if mode == "auto" and payload.get("o") == 1 and payload.get("r") == 1:
                        auth_block = "nickname_taken"
                        return
            if auth_block is None:
                original_handle(packet)

        bot.session.registration.handle = handle_auth
        if not bot.api.connect():
            if stopping:
                report("stopped")
                return 0
            if not (bot.session.is_reconnecting() or bot.session.is_handshake_recovery_pending()):
                report(network_failure or "connection_failed")
                return 1
        while not stopping:
            if auth_block is not None:
                report(auth_block)
                return 1
            if bot.session.is_reconnecting():
                report("connecting")
            elif network_failure is not None:
                report(network_failure)
                return 1
            elif bot.api.is_connected():
                if request.exists():
                    try:
                        spawn_id = json.loads(request.read_text())["id"]
                    finally:
                        request.unlink(missing_ok=True)
                    with lock:
                        offered = spawn_options is not None and any(
                            type(item) is int and item == spawn_id for item in spawn_options
                        )
                    if offered:
                        sent = bot.api.select_spawn(spawn_id)
                        with lock:
                            spawn_choice_sent = bool(sent)
                            note(f"Выбор спавна {spawn_id}: " + ("поставлен в очередь" if sent else "не отправлен"))
                    else:
                        with lock:
                            note("Выбор спавна отклонён: ID не подтверждён меню")
                auth_state = bot.session.registration.status()["state"]
                with lock:
                    send_stopq = (mode == "auto" and not tutorial and tutorial_quest_active
                                  and not tutorial_skip_attempted
                                  and auth_state in ("submitted", "authenticated"))
                    if send_stopq:
                        tutorial_skip_attempted = True
                if send_stopq:
                    try:
                        bot.api.sendchat("/stopq")
                        with lock:
                            note("Пролог: команда /stopq передана движку; результат не подтверждён")
                    except Exception as exc:
                        with lock:
                            tutorial_skip_error = True
                            note("Пролог: ошибка отправки /stopq (" + type(exc).__name__ + ")")
                if (mode == "auto" and not tutorial and tutorial_skip_attempted and not tutorial_skip_error
                        and not tutorial_confirmation_attempted
                        and auth_state in ("submitted", "authenticated")):
                    dialog = bot.api.GetDialog()
                    if is_tutorial_confirmation(dialog):
                        tutorial_confirmation_attempted = True
                        try:
                            tutorial_confirmation_sent = bool(bot.api.SendDialogResponse(r=1, i=""))
                            with lock:
                                note("Пролог: подтверждение «Прекратить» передано движку"
                                     if tutorial_confirmation_sent else "Пролог: подтверждение не отправлено")
                        except Exception as exc:
                            with lock:
                                note("Пролог: ошибка подтверждения (" + type(exc).__name__ + ")")
                if tutorial:
                    try:
                        process_tutorial_events(bot.api)
                    except (ValueError, KeyError, TypeError, RuntimeError, OverflowError) as exc:
                        driver.control(bot.api, "halt")
                        tutorial_log("Ошибка события обучения: " + type(exc).__name__)
                execute_control(bot.api, auth_state)
                if tutorial:
                    with lock:
                        cp, icons, labels, blocked = checkpoint, map_icons.copy(), nearby_labels, frozen
                        if cp is None and race_checkpoint:
                            cp = race_checkpoint["position"]
                        has_npc = bool(npc_keys)
                    try:
                        dialog = bot.api.GetDialog()
                        dialog_open = (not slava_dialog_allows_interaction(dialog)
                                       and (not answered_dialog or dialog.get("updated_at") != answered_dialog))
                        active = prepare_story(bot.api, auth_state)
                        driver.tick(bot.api, checkpoint=cp, icons=icons, labels=labels, frozen=blocked,
                                    npc_open=has_npc, dialog_open=dialog_open,
                                    active=active)
                    except (ValueError, KeyError, TypeError, RuntimeError, OverflowError, AttributeError) as exc:
                        driver.control(bot.api, "halt")
                        tutorial_log("Ошибка действия обучения: " + type(exc).__name__)
                api = bot.api
                dialog = api.GetDialog()
                character = {
                    "id": api.getbotid(), "position": api.getbotposition(),
                    "target": api.getbottargetposition(), "interior": api.getbotinterior(),
                    "health": api.getbothealth(), "armour": api.getbotarmour(),
                    "money": api.getbotmoney(), "skin": api.getbotskin(),
                    "sync": api.getbotsyncstate(),
                    "dialog": safe_interface_value(dialog) if dialog else None,
                }
                if tutorial and time.monotonic() >= next_label_scan:
                    next_label_scan = time.monotonic() + 1.0
                    position = character["position"]
                    labels = []
                    try:
                        for label_id, label in api.getall3dtextlabels().items():
                            if label.get("attached_player_id") != 65535 or label.get("attached_vehicle_id") != 65535:
                                continue
                            point = (label["x"], label["y"], label["z"])
                            distance = math.dist(position, point)
                            if distance <= 100:
                                labels.append({"id": label_id, "text": clean(label.get("text"))[:120],
                                               "position": [round(v, 2) for v in point], "distance": round(distance, 1)})
                        labels = sorted(labels, key=lambda item: (not slava_label(item["text"]), item["distance"]))[:10]
                        with lock:
                            old = {item["id"] for item in nearby_labels}
                            for item in labels:
                                if item["id"] not in old:
                                    tutorial_trace.append(f"3D label {item['id']}: {item['text']} {item['position']}")
                            nearby_labels = labels
                    except (ValueError, TypeError, KeyError, RuntimeError):
                        pass
                    try:
                        pickups = []
                        all_pickups = api.getallpickups()
                        for pickup_id, pickup in all_pickups.items():
                            point = (pickup["x"], pickup["y"], pickup["z"])
                            distance = math.dist(position, point)
                            if distance <= 25:
                                pickups.append({"id": pickup_id, "model": pickup["model_id"],
                                                "type": pickup["spawn_type"],
                                                "position": [round(v, 2) for v in point],
                                                "distance": round(distance, 2)})
                        with lock:
                            pickup_scan = {"state": "ok", "total": len(all_pickups), "within_25m": len(pickups)}
                            nearby_pickups = sorted(pickups, key=lambda item: item["distance"])[:15]
                    except (ValueError, TypeError, KeyError, RuntimeError) as exc:
                        with lock:
                            nearby_pickups = []
                            pickup_scan = {"state": "error", "error": type(exc).__name__}
                report(auth_state)
            elif bot.session.is_handshake_recovery_pending():
                report("connecting")
            else:
                report("disconnected")
                return 1
            time.sleep(0.1 if tutorial else 1)
        report("stopped")
        return 0
    except Exception as exc:
        record_failure("error", "worker", type(exc).__name__)
        report("error")
        return 1
    finally:
        if bot is not None:
            bot.close()


if __name__ == "__main__":
    sys.exit(worker(Path(sys.argv[1]), sys.argv[2], len(sys.argv) > 3 and sys.argv[3] == "tutorial"))
