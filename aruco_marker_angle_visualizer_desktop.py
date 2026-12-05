#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ArUco Marker Native Server (Pure Python OpenCV + WebSocket)
===========================================================

Цей модуль:
1. Захоплює відео з вебкамери напряму через OpenCV (без участі браузера).
2. Детектує ArUco-маркери за допомогою нативної бібліотеки cv2.aruco.
3. Обчислює кут нахилу маркера до горизонту [-180.0, +180.0] градусів.
4. Відображає високопродуктивне нативне вікно з рамкою, осями та кутом.
5. Транслює дані у Scratch (4-Cat-Run-SmartPhone.sb3, 6-Ping-Pong-SmartPhone_4Players.sb3) через WebSocket на порту 8767
   із фіксованою частотою 20 Гц (кожні 50 мс) у форматі:
   {"markers": {"<id>": {"angle_x": <кут>, ...}, ...}}
"""

import os
import sys
import time
import json
import asyncio
import threading
import argparse
import cv2

try:
    import websockets
except ImportError:
    print("Помилка: бібліотека 'websockets' не встановлена. Встановіть її командою: pip install websockets")
    sys.exit(1)

from ArUcoNative.camera import create_camera
from ArUcoNative.detector import NativeArucoDetector
from ArUcoNative.angle import calculate_tilt_angle
from ArUcoNative.filters.ema_filter import AngleEmaFilter
from ArUcoNative.speed import MarkerSpeedTracker
from ArUcoNative.visualization import draw_marker_info, draw_hud, draw_bottom_hud

# Глобальний стан для трансляції
STATE_LOCK = threading.Lock()
CONNECTED_CLIENTS = set()

SENSOR_DATA = {
    "markers": {}
}

ALL_SENSOR_FIELDS = (
    "accX",
    "accY",
    "angle_x",
    "angle_y",
    "marker_id",
    "speed_px",
    "speed_cm",
    "max_speed_px",
    "max_speed_cm",
    "vel_x",
    "vel_y",
    "pos_x",
    "pos_y",
)

# Список активних полів для передачі у WebSocket (None = передавати всі поля)
ACTIVE_FIELDS = None

IS_RUNNING = True

def build_ws_payload(sensor_data, active_fields):
    """Формує JSON-рядок для WebSocket з урахуванням фільтра полів."""
    markers = sensor_data.get("markers", {})
    if not active_fields:
        return json.dumps({"markers": markers})

    filtered_markers = {
        mid: {k: m_data[k] for k in active_fields if k in m_data}
        for mid, m_data in markers.items()
    }
    return json.dumps({"markers": filtered_markers})

def load_config(config_path):
    """Завантажує налаштування з config.json, якщо файл існує."""
    if not config_path or not os.path.isfile(config_path):
        return {}, False
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            print(f"[Config] Попередження: {config_path} має містити JSON-об'єкт. Використано значення за замовчуванням.")
            return {}, False
        return data, True
    except Exception as e:
        print(f"[Config] Помилка читання {config_path}: {e}. Використано значення за замовчуванням.")
        return {}, False

def parse_fields_option(raw_fields):
    """Перетворює параметр fields (список або рядок через кому) у валідний кортеж полів або None (усі поля)."""
    if raw_fields is None:
        return None
    if isinstance(raw_fields, str):
        stripped = raw_fields.strip()
        if not stripped or stripped.lower() == "all":
            return None
        items = [x.strip() for x in stripped.split(",") if x.strip()]
    elif isinstance(raw_fields, (list, tuple)):
        items = [str(x).strip() for x in raw_fields if str(x).strip()]
    else:
        return None

    if not items:
        return None

    valid = []
    unknown = []
    for item in items:
        if item in ALL_SENSOR_FIELDS:
            if item not in valid:
                valid.append(item)
        else:
            unknown.append(item)

    if unknown:
        print(f"[Config] Попередження: невідомі поля в fields будуть проігноровані: {', '.join(unknown)}")
        print(f"[Config] Доступні поля: {', '.join(ALL_SENSOR_FIELDS)}")

    return tuple(valid) if valid else None

async def broadcast_loop():
    """Безперервна трансляція стану сенсора з частотою 20 Гц (50 мс) для Scratch."""
    while IS_RUNNING:
        try:
            with STATE_LOCK:
                if CONNECTED_CLIENTS:
                    payload = build_ws_payload(SENSOR_DATA, ACTIVE_FIELDS)
                    clients = list(CONNECTED_CLIENTS)
                else:
                    clients = []

            if clients:
                await asyncio.gather(
                    *[client.send(payload) for client in clients],
                    return_exceptions=True
                )
        except Exception:
            pass

        await asyncio.sleep(0.05)  # 20 Гц

async def ws_handler(websocket):
    """Обробник підключення нових клієнтів (Scratch тощо)."""
    with STATE_LOCK:
        CONNECTED_CLIENTS.add(websocket)
        total = len(CONNECTED_CLIENTS)
        init_payload = build_ws_payload(SENSOR_DATA, ACTIVE_FIELDS)

    print(f"\n[WS] Новий клієнт підключився до порту 8767. Всього клієнтів: {total}")

    # Відразу надсилаємо поточний стан
    try:
        await websocket.send(init_payload)
    except Exception:
        pass

    try:
        # Очікуємо закриття клієнтом з'єднання
        await websocket.wait_closed()
    finally:
        with STATE_LOCK:
            CONNECTED_CLIENTS.discard(websocket)
            total = len(CONNECTED_CLIENTS)
        print(f"\n[WS] Клієнт від'єднався. Залишилось клієнтів: {total}")

def start_websocket_thread(ws_port):
    """Запускає WebSocket-сервер в окремому фоновому потоці."""
    async def run_server():
        try:
            async with websockets.serve(ws_handler, "0.0.0.0", ws_port):
                print(f"[WS] WebSocket-сервер успішно запущено на ws://localhost:{ws_port}")
                broadcast_task = asyncio.create_task(broadcast_loop())
                while IS_RUNNING:
                    await asyncio.sleep(0.2)
        except Exception as e:
            print(f"\n[WS Error] Помилка WebSocket сервера на порту {ws_port}: {e}")

    def thread_target():
        asyncio.run(run_server())

    ws_thread = threading.Thread(target=thread_target, daemon=True)
    ws_thread.start()
    return ws_thread

def main():
    global IS_RUNNING, SENSOR_DATA, ACTIVE_FIELDS

    default_config_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")

    pre_parser = argparse.ArgumentParser(add_help=False)
    pre_parser.add_argument("--config", type=str, default=default_config_path)
    pre_args, _ = pre_parser.parse_known_args()
    cfg, cfg_loaded = load_config(pre_args.config)

    parser = argparse.ArgumentParser(
        description="ArUco Native Tracker & WebSocket Relay for Scratch (Pure Python OpenCV)"
    )
    parser.add_argument(
        "--config",
        type=str,
        default=default_config_path,
        help="Шлях до файлу конфігурації JSON. За замовчуванням: config.json поруч зі скриптом"
    )
    parser.add_argument(
        "--camera",
        type=int,
        default=cfg.get("camera", 0),
        help="Номер вебкамери (0 - зовнішня/Logi C310, 1 - вбудована). За замовчуванням: 0"
    )
    parser.add_argument(
        "--dict",
        type=str,
        default=cfg.get("dict", "DICT_4X4_1000"),
        help="Словник ArUco (DICT_4X4_1000, DICT_4X4_50, DICT_6X6_250 тощо). За замовчуванням: DICT_4X4_1000"
    )
    parser.add_argument(
        "--port",
        type=int,
        default=cfg.get("port", 8767),
        help="WebSocket-порт для Scratch. За замовчуванням: 8767"
    )
    parser.add_argument(
        "--width",
        type=int,
        default=cfg.get("width", 640),
        help="Ширина кадру камери. За замовчуванням: 640"
    )
    parser.add_argument(
        "--height",
        type=int,
        default=cfg.get("height", 480),
        help="Висота кадру камери. За замовчуванням: 480"
    )
    parser.add_argument(
        "--marker-size",
        type=float,
        default=cfg.get("marker_size", 3.0),
        help="Фізичний розмір сторони маркера в см для обчислення швидкості в см/с. За замовчуванням: 3.0"
    )
    parser.add_argument(
        "--fields",
        type=str,
        default=None,
        help="Список полів JSON через кому (наприклад: angle_x або angle_x,pos_x; 'all' — усі поля). Перевизначає config.json"
    )
    parser.add_argument(
        "--fast-shutter",
        action="store_true",
        default=bool(cfg.get("fast_shutter", False)),
        help="Увімкнути режим короткої витримки камери для зменшення Motion Blur (якщо підтримується драйвером)"
    )
    parser.add_argument(
        "--no-filter",
        action="store_true",
        default=bool(cfg.get("no_filter", False)),
        help="Вимкнути фільтр згладжування кута (EMA)"
    )
    parser.add_argument(
        "--no-preview",
        action="store_true",
        default=bool(cfg.get("no_preview", False)),
        help="Вимкнути графічне вікно OpenCV (робота виключно у фоні)"
    )

    args = parser.parse_args()
    raw_fields = args.fields if args.fields is not None else cfg.get("fields")
    ACTIVE_FIELDS = parse_fields_option(raw_fields)

    print("=" * 74)
    print("      ArUco Native Tracker (Pure Python OpenCV -> Scratch)")
    print("=" * 74)
    print(f"Конфігурація:       {args.config if cfg_loaded else 'не знайдено (вбудовані значення)'}")
    print(f"Активна камера:     #{args.camera} (змініть через --camera={args.camera})")
    print(f"Словник ArUco:      {args.dict}")
    print(f"WebSocket порт:     ws://localhost:{args.port} (для Scratch)")
    print(f"Поля JSON:          {', '.join(ACTIVE_FIELDS) if ACTIVE_FIELDS else 'усі поля'}")
    print(f"Роздільна здатність:{args.width}x{args.height}")
    print(f"Розмір маркера:     {args.marker_size} см (для см/с)")
    print(f"Згладжування (EMA): {'Вимкнено' if args.no_filter else 'Увімкнено (alpha=0.35)'}")
    print("-" * 74)

    # 1. Запуск WebSocket-сервера для Scratch
    start_websocket_thread(args.port)

    # 2. Ініціалізація детектора ArUco та окремих фільтрів/трекерів для кожного маркера
    detector = NativeArucoDetector(args.dict)
    angle_filters = {}
    speed_trackers = {}

    # 3. Ініціалізація камери
    try:
        cap = create_camera(args.camera, args.width, args.height)
        if args.fast_shutter:
            try:
                cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 0.25)
                cap.set(cv2.CAP_PROP_EXPOSURE, -6)
                print("[Camera] Режим короткої витримки (--fast-shutter) активовано.")
            except Exception:
                pass
    except RuntimeError as e:
        print(f"\nПомилка: {e}")
        return

    window_name = "ArUco Native Tracker (for Scratch) [Press 'q' or 'Esc' to exit]"
    if not args.no_preview:
        cv2.namedWindow(window_name, cv2.WINDOW_AUTOSIZE)

    prev_time = time.time()
    fps = 30.0

    print("\n[OK] Трекер успішно запущено. Покажіть ArUco маркер камері.")
    print("     Для виходу натисніть клавішу 'q' або 'Esc' у вікні перегляду.\n")

    try:
        while True:
            ret, frame = cap.read()
            if not ret or frame is None:
                time.sleep(0.01)
                continue

            current_time = time.time()
            dt = current_time - prev_time
            prev_time = current_time
            if dt > 0:
                fps = 0.9 * fps + 0.1 * (1.0 / dt)

            # Детекція маркерів
            corners_list, ids = detector.detect(frame)

            detected_markers = {}
            detected_speed_map = {}
            current_frame_ids = set()

            if ids is not None and len(ids) > 0:
                flat_ids = ids.flatten()
                for i in range(len(flat_ids)):
                    m_id = int(flat_ids[i])
                    if m_id in current_frame_ids:
                        continue
                    current_frame_ids.add(m_id)
                    m_corners = corners_list[i].reshape(-1, 2)

                    if not args.no_filter and m_id not in angle_filters:
                        angle_filters[m_id] = AngleEmaFilter(alpha=0.35)
                    if m_id not in speed_trackers:
                        speed_trackers[m_id] = MarkerSpeedTracker(marker_size_cm=args.marker_size)

                    raw_angle = calculate_tilt_angle(m_corners)
                    smooth_angle = angle_filters[m_id].update(raw_angle) if not args.no_filter else raw_angle
                    m_speed_data = speed_trackers[m_id].update(m_corners, current_time)
                    detected_speed_map[m_id] = m_speed_data

                    if m_speed_data.get("is_detected"):
                        detected_markers[str(m_id)] = {
                            "accX": 0.0,
                            "accY": 0.0,
                            "angle_x": smooth_angle,
                            "angle_y": 0.0,
                            "marker_id": m_id,
                            "speed_px": m_speed_data["speed_px"],
                            "speed_cm": m_speed_data["speed_cm"] if m_speed_data["speed_cm"] is not None else 0.0,
                            "max_speed_px": m_speed_data["max_speed_px"],
                            "max_speed_cm": m_speed_data["max_speed_cm"] if m_speed_data["max_speed_cm"] is not None else 0.0,
                            "vel_x": m_speed_data["vx_px"],
                            "vel_y": m_speed_data["vy_px"],
                            "pos_x": m_speed_data["center_x"],
                            "pos_y": m_speed_data["center_y"]
                        }

                    if not args.no_preview:
                        draw_marker_info(frame, m_corners, m_id, smooth_angle)

            # Обробка пропуску кадрів для маркерів, які тимчасово зникли з кадру
            for m_id, tracker in speed_trackers.items():
                if m_id not in current_frame_ids:
                    tracker.on_frame_missing(current_time)
                    if tracker.missing_frames > tracker.max_missing_frames:
                        if m_id in angle_filters:
                            angle_filters[m_id].reset()

            # Вибір основного маркера (найменший ID) для відображення в HUD та консолі
            detected_marker_id = None
            detected_angle = None
            speed_data = None

            if detected_markers:
                primary_id = min(int(k) for k in detected_markers.keys())
                primary_marker = detected_markers[str(primary_id)]
                detected_marker_id = primary_id
                detected_angle = primary_marker["angle_x"]
                speed_data = detected_speed_map.get(primary_id)
            elif speed_trackers:
                fallback_id = min(speed_trackers.keys())
                speed_data = speed_trackers[fallback_id].get_current_data()

            # Оновлення стану для трансляції у Scratch
            with STATE_LOCK:
                SENSOR_DATA["markers"] = detected_markers
                clients_cnt = len(CONNECTED_CLIENTS)

            # Консольний динамічний рядок
            if detected_markers:
                sorted_ids = sorted(int(k) for k in detected_markers.keys())
                marker_str = ",".join(f"#{mid}" for mid in sorted_ids)
            else:
                marker_str = "N/A"
            angle_str = f"{detected_angle:+6.1f}°" if detected_angle is not None else "  ---  "
            speed_cm = speed_data["speed_cm"] if speed_data and speed_data.get("is_detected") and speed_data["speed_cm"] is not None else 0.0
            max_speed_cm = speed_data["max_speed_cm"] if speed_data and speed_data["max_speed_cm"] is not None else 0.0
            speed_str = f"{speed_cm:4.1f} cm/s" if detected_marker_id is not None else "   ---   "
            max_str = f"{max_speed_cm:4.1f} cm/s"
            print(
                f"\r[Native Tracker] FPS: {fps:4.1f} | Маркери: {marker_str:<10} | "
                f"angle_x: {angle_str} | Speed: {speed_str} | Max: {max_str} | WS: {clients_cnt}   ",
                end="",
                flush=True
            )

            # Візуалізація вікна OpenCV
            if not args.no_preview:
                draw_hud(frame, args.camera, fps, clients_cnt, detected_angle, detected_marker_id)
                draw_bottom_hud(frame, speed_data, args.marker_size)
                cv2.imshow(window_name, frame)

                key = cv2.waitKey(1)
                if key != -1:
                    key_low = key & 0xFF
                    # 'q'/'Q', 'й'/'Й' (CP1251 та Unicode для укр. розкладки) або Esc
                    if key in (27, ord('q'), ord('Q'), ord('й'), ord('Й')) or key_low in (27, ord('q'), ord('Q'), 233, 201):
                        break
                    # 'r'/'R', 'к'/'К' (CP1251 та Unicode) — скидання Speed-max для всіх маркерів
                    elif key in (ord('r'), ord('R'), ord('к'), ord('К')) or key_low in (ord('r'), ord('R'), 234, 202):
                        for tracker in speed_trackers.values():
                            tracker.reset_max()

                # Завершення при закритті вікна кнопкою [X]
                if cv2.getWindowProperty(window_name, cv2.WND_PROP_VISIBLE) < 1:
                    break

    except KeyboardInterrupt:
        print("\n\nЗупинка за сигналом Ctrl+C...")
    finally:
        IS_RUNNING = False
        cap.release()
        if not args.no_preview:
            cv2.destroyAllWindows()
        print("\nКамеру закрито, роботу завершено.")

if __name__ == "__main__":
    main()
