"""
Локальный прокси-релей (замена pproxy, которая странно парсит -r).

Что делает: слушает на 127.0.0.1:8899 БЕЗ авторизации. Любое соединение
(в первую очередь CONNECT для HTTPS) форвардит на устройство из пула
(см. proxy_pool.py — сейчас это LTE.Center, было mobpool.proxy.market),
сам подставляя Proxy-Authorization за кулисами. Chrome/SeleniumBase
никогда не видит запрос логина/пароля — а WB/Ozon на другом конце видят
ровно тот же IP устройства, что и раньше.

Список конкретных устройств и переключение между ними при сбое — в
proxy_pool.py (общий модуль, тот же, что использует wb_parser.py и
ozon_parser.py для прямых curl_cffi-запросов). Это значит: если
устройство #1 не отвечает, релей сам пробует #2, #3... — Chrome даже не
заметит, что что-то пошло не так, просто соединение установится чуть
позже. Какое устройство сработало — запоминается в общем state-файле на
диске, так что и прямые запросы, и следующий запуск релея начнут именно
с него.

Только стандартная библиотека (socket, threading) плюс proxy_pool.py
(тоже только стандартная библиотека) — ничего устанавливать не нужно.

Запуск (оставить работающим в отдельном окне CMD на всё время тестов):
    python local_proxy_relay.py

После этого SeleniumBase указывайте на 127.0.0.1:8899 без логина/пароля.
"""

import base64
import socket
import threading

import proxy_pool

LISTEN_HOST = "127.0.0.1"
LISTEN_PORT = 8899

# Таймаут на ОДНУ попытку соединения с конкретным устройством прокси,
# прежде чем переключиться на следующее по списку (см. proxy_pool.py).
#
# ИСТОРИЯ: было 15, потом снижено до 5 (расчёт был на то, что при загрузке
# страницы браузер открывает много параллельных соединений, и перебор
# мёртвых устройств по 15с даёт слишком большую суммарную задержку). На
# практике 5с оказалось СЛИШКОМ жёстко — мобильные устройства иногда
# отвечают за 6-9 секунд даже будучи полностью живыми (реальный round-trip
# через физическую SIM), и на таком коротком таймауте абсолютно рабочие
# устройства ошибочно помечались как мёртвые ещё до того, как успевали
# ответить. Возврат к более щадящему значению — лучше подождать лишние
# секунды на живом устройстве, чем гарантированно отбросить его.
POOL_ATTEMPT_TIMEOUT = 12

# ВАЖНО: у LTE.Center трафик безлимитный (в отличие от прежнего
# provider.market) — так что дело больше НЕ в экономии денег за байты.
# Причина оставить этот белый список та же по духу, но другая по сути:
# тариф "Общий" делит устройство на скорость 3 Мбит/с, 100 TCP-соединений
# и до 5 клиентов ОДНОВРЕМЕННО на одном порту — узкое, разделяемое
# горлышко. Если пустить сюда всю фоновую болтовню Chrome (Google Safe
# Browsing, телеметрию, синхронизацию — см. в логах "БЛОКИРОВАНО (не
# WB/Ozon-домен)") — она будет реально конкурировать за те же 100
# соединений и те же 3 Мбит/с с запросами к WB/Ozon, замедляя именно то,
# что важно. Хост блокируется ДО открытия соединения к устройству — то
# есть не тратится ни соединение, ни полоса, даже если что-то на
# компьютере (например, системный прокси Windows) случайно или ошибочно
# указывает именно на этот релей.
ALLOWED_HOST_SUFFIXES = (
    # Wildberries
    "wildberries.ru",
    "wb.ru",
    "wbbasket.ru",
    "wbcontent.net",
    "geobasket.ru",
    # Ozon — два РАЗНЫХ зарегистрированных домена (не поддомены друг
    # друга!), оба реально встретились в живых запросах: основной сайт на
    # ozon.ru, CDN-картинки/статика/видео — на ozone.ru.
    "ozon.ru",
    "ozone.ru",
    "ozonusercontent.com",
)


def is_allowed_host(host: str) -> bool:
    host = host.lower().strip(".")
    return any(host == suf or host.endswith("." + suf) for suf in ALLOWED_HOST_SUFFIXES)


def _auth_header_for(pool: dict) -> str:
    raw = f"{pool['user']}:{pool['password']}".encode()
    return "Basic " + base64.b64encode(raw).decode()


def pipe(src: socket.socket, dst: socket.socket) -> None:
    try:
        while True:
            data = src.recv(8192)
            if not data:
                break
            dst.sendall(data)
    except OSError:
        pass
    finally:
        for s in (src, dst):
            try:
                s.close()
            except OSError:
                pass


def extract_host(target: str, request: bytes) -> str:
    """Достаёт хост из CONNECT-таргета (host:port) или из обычного запроса
    (абсолютный URL в строке запроса, иначе заголовок Host)."""
    if ":" in target and "/" not in target:
        return target.rsplit(":", 1)[0]
    if "://" in target:
        rest = target.split("://", 1)[1]
        return rest.split("/", 1)[0].split(":", 1)[0]
    for line in request.split(b"\r\n"):
        if line.lower().startswith(b"host:"):
            host = line.split(b":", 1)[1].strip().decode(errors="replace")
            return host.split(":", 1)[0]
    return target.split(":", 1)[0]


def reject(client_sock: socket.socket, host: str) -> None:
    print(f"  🚫 БЛОКИРОВАНО (не WB/Ozon-домен): {host!r} — апстрим даже не открываем, "
          f"мобильный трафик не тратится. Если видите это часто — проверьте системные "
          f"настройки прокси Windows, что-то стучится сюда не по делу.")
    try:
        client_sock.sendall(b"HTTP/1.1 403 Forbidden\r\n\r\n")
    except OSError:
        pass


def handle_client(client_sock: socket.socket, addr) -> None:
    upstream = None
    try:
        request = client_sock.recv(8192)
        if not request:
            return

        first_line = request.split(b"\r\n", 1)[0]
        parts = first_line.split(b" ")
        method = parts[0] if parts else b""
        target = parts[1].decode(errors="replace") if len(parts) > 1 else "?"

        host = extract_host(target, request)
        if not is_allowed_host(host):
            reject(client_sock, host)
            return

        pool_order = proxy_pool.get_pool_order(host=proxy_pool._session_domain(host))

        if method == b"CONNECT":
            print(f"[{addr[0]}] CONNECT {target}")
            # Перебираем пулы: для каждого — открываем TCP, шлём CONNECT,
            # смотрим на статус. Если апстрим ответил не 200 (например,
            # это конкретное устройство сейчас не пускает) — закрываем и
            # пробуем следующее, а не сдаёмся сразу, как было раньше.
            resp = b""
            used_pool = None
            for pool in pool_order:
                try:
                    candidate = socket.create_connection((pool["host"], pool["port"]), timeout=POOL_ATTEMPT_TIMEOUT)
                except OSError as e:
                    print(f"    · {pool['user']}: TCP до {pool['host']}:{pool['port']} не открылся — {e}")
                    continue

                connect_req = (
                    f"CONNECT {target} HTTP/1.1\r\n"
                    f"Host: {target}\r\n"
                    f"Proxy-Authorization: {_auth_header_for(pool)}\r\n"
                    f"Proxy-Connection: Keep-Alive\r\n\r\n"
                ).encode()
                try:
                    candidate.sendall(connect_req)
                    candidate_resp = b""
                    while b"\r\n\r\n" not in candidate_resp:
                        chunk = candidate.recv(4096)
                        if not chunk:
                            break
                        candidate_resp += chunk
                except OSError as e:
                    print(f"    · {pool['user']}: TCP оборвался во время CONNECT — {e}")
                    candidate.close()
                    continue

                status_line = candidate_resp.split(b"\r\n", 1)[0]
                if b" 200 " in status_line:
                    upstream = candidate
                    resp = candidate_resp
                    used_pool = pool
                    break
                shown = status_line.decode(errors="replace").strip() or "(пустой ответ — соединение закрылось до статуса)"
                print(f"    · {pool['user']}: апстрим ответил {shown!r}")
                candidate.close()

            if upstream is None:
                print(f"  ❌ ни один из {len(pool_order)} пул(ов) прокси не пропустил CONNECT")
                try:
                    client_sock.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                except OSError:
                    pass
                return

            proxy_pool.mark_pool_good(used_pool, host=host)
            client_sock.sendall(resp)

            t1 = threading.Thread(target=pipe, args=(client_sock, upstream), daemon=True)
            t2 = threading.Thread(target=pipe, args=(upstream, client_sock), daemon=True)
            t1.start()
            t2.start()
            t1.join()
            t2.join()
        else:
            print(f"[{addr[0]}] {method.decode(errors='replace')} {target}")
            header_end = request.find(b"\r\n\r\n")
            if header_end == -1:
                header_end = len(request)

            upstream = None
            used_pool = None
            for pool in pool_order:
                try:
                    candidate = socket.create_connection((pool["host"], pool["port"]), timeout=POOL_ATTEMPT_TIMEOUT)
                except OSError as e:
                    print(f"    · {pool['user']}: TCP до {pool['host']}:{pool['port']} не открылся — {e}")
                    continue
                new_request = (
                    request[:header_end]
                    + f"\r\nProxy-Authorization: {_auth_header_for(pool)}".encode()
                    + request[header_end:]
                )
                try:
                    candidate.sendall(new_request)
                except OSError as e:
                    print(f"    · {pool['user']}: TCP оборвался при отправке запроса — {e}")
                    candidate.close()
                    continue
                upstream = candidate
                used_pool = pool
                break

            if upstream is None:
                print(f"  ❌ ни один из {len(pool_order)} пул(ов) прокси не принял соединение")
                try:
                    client_sock.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
                except OSError:
                    pass
                return

            proxy_pool.mark_pool_good(used_pool, host=host)
            t1 = threading.Thread(target=pipe, args=(client_sock, upstream), daemon=True)
            t2 = threading.Thread(target=pipe, args=(upstream, client_sock), daemon=True)
            t1.start()
            t2.start()
            t1.join()
            t2.join()
    except Exception as e:
        print(f"[{addr[0]}] ошибка: {e}")
    finally:
        for s in (client_sock, upstream):
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass


def main() -> None:
    server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind((LISTEN_HOST, LISTEN_PORT))
    server.listen(100)
    print(f"Релей слушает на {LISTEN_HOST}:{LISTEN_PORT}")
    print(f"Пулов прокси в ротации: {len(proxy_pool.POOLS)} (см. proxy_pool.py)")
    # Печатаем первые буквы логинов первых устройств — чтобы визуально
    # СВЕРИТЬ при каждом запуске "это точно свежий список из файла на
    # диске?", а не гадать, не остался ли где-то работать старый процесс
    # со старым списком, загруженным в память при ЕГО запуске (замена
    # файла на диске не влияет на уже запущенный процесс — Python не
    # перечитывает модули сам по себе).
    sample = ", ".join(p["user"][:5] + "…" for p in proxy_pool.POOLS[:3])
    print(f"Первые устройства пула (сверьте с вашим актуальным списком): {sample}")
    print("Ctrl+C для остановки\n")

    try:
        while True:
            client_sock, addr = server.accept()
            threading.Thread(target=handle_client, args=(client_sock, addr), daemon=True).start()
    except KeyboardInterrupt:
        print("\nОстановлено")
    finally:
        server.close()


if __name__ == "__main__":
    main()
