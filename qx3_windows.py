"""Windows QX3 capture through the local usbipd-win service."""

import queue
import socket
import struct
import threading
import time

from PIL import Image


DEVICE = struct.Struct("!256s32sIIIHHHBBBBBB")
OPERATION = struct.Struct("!HHI")
URB = struct.Struct("!5I5i8s")
ISO = struct.Struct("!4i")
SETUP = struct.Struct("<BBHHH")
WIDTH, HEIGHT = 352, 288
ENDPOINT = 1
PACKET_SIZE, PACKETS_PER_TRANSFER, TRANSFER_COUNT = 960, 16, 5


def receive(connection, size):
    data = bytearray()
    while len(data) < size:
        chunk = connection.recv(size - len(data))
        if not chunk:
            raise OSError("USB-соединение с QX3 закрыто.")
        data.extend(chunk)
    return bytes(data)


def local_usbip():
    try:
        return socket.create_connection(("127.0.0.1", 3240), timeout=3)
    except OSError as error:
        raise OSError("Для QX3 запустите службу usbipd-win и откройте доступ к микроскопу.") from error


def usbip_request(connection, request, response, data=b""):
    connection.sendall(OPERATION.pack(0x0111, request, 0) + data)
    version, operation, status = OPERATION.unpack(receive(connection, OPERATION.size))
    if version != 0x0111 or operation != response or status:
        raise OSError(f"usbipd-win отклонил запрос QX3 (статус {status}).")


def find_bus_id():
    with local_usbip() as connection:
        usbip_request(connection, 0x8005, 0x0005)
        count, = struct.unpack("!I", receive(connection, 4))
        if count > 256:
            raise OSError("Некорректный список устройств usbipd-win.")
        for _ in range(count):
            descriptor = DEVICE.unpack(receive(connection, DEVICE.size))
            receive(connection, descriptor[-1] * 4)
            if descriptor[5:7] == (0x0813, 0x0001):
                return descriptor[1]
    raise OSError("QX3 не найден в usbipd-win. Подключите микроскоп и откройте доступ к нему.")


class UsbCamera:
    def __init__(self):
        bus_id = find_bus_id()
        self.connection = local_usbip()
        try:
            usbip_request(self.connection, 0x8003, 0x0003, bus_id)
            descriptor = DEVICE.unpack(receive(self.connection, DEVICE.size))
            if descriptor[5:7] != (0x0813, 0x0001):
                raise OSError("Подключённое устройство не является QX3.")
            self.device = (descriptor[2] << 16) | descriptor[3]
        except BaseException:
            self.connection.close()
            raise
        self.sequence = 0
        self.directions = {}
        self.iso_pending = set()
        self.image = bytearray()
        self.frames = []
        self.shutter_down = False

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.connection.close()

    def submit(self, direction, endpoint, flags, length, packets=0, setup=bytes(8), data=b""):
        self.sequence += 1
        self.directions[self.sequence] = direction
        request = URB.pack(1, self.sequence, self.device, direction, endpoint, flags,
                           length, 0, packets, 1 if packets else 0, setup)
        self.connection.sendall(request + data)
        return self.sequence

    def response(self):
        command, sequence, _, _, _, status, length, _, packets, _, _ = URB.unpack(
            receive(self.connection, URB.size),
        )
        if command != 3 or not 0 <= length <= 65536 or not -1 <= packets <= PACKETS_PER_TRANSFER:
            raise OSError("Некорректный ответ usbipd-win на запрос QX3.")
        direction = self.directions.pop(sequence, None)
        if direction is None:
            raise OSError("usbipd-win вернул неизвестный запрос QX3.")
        data = receive(self.connection, length if direction else 0)
        if sequence in self.iso_pending:
            self.iso_pending.remove(sequence)
            sizes = receive(self.connection, max(0, packets) * ISO.size)
            self.queue_iso()
            self.consume_iso(data, sizes)
        return sequence, status, data

    def control(self, request_type, request, value=0, index=0, length=0, data=b""):
        direction = int(bool(request_type & 0x80))
        count = length if direction else len(data)
        setup = SETUP.pack(request_type, request, value, index, count)
        for retry in range(4):
            target = self.submit(direction, 0, 0, count, setup=setup, data=data)
            while True:
                sequence, status, response = self.response()
                if sequence == target:
                    break
            if status == 0:
                return response
            if status != -32 or retry == 3:
                raise OSError(f"QX3 отклонил USB-команду {request:02X} (код {status}).")

    def read(self, request, length, a=0, b=0, c=0, d=0):
        result = self.control(0xC0, request, a | (b << 8), c | (d << 8), length)
        if len(result) != length:
            raise OSError("QX3 вернул неполный ответ.")
        return result

    def write(self, request, a=0, b=0, c=0, d=0, data=b""):
        self.control(0x40, request, a | (b << 8), c | (d << 8), data=data)

    def initialize(self):
        # CPiA startup, with full-size uncompressed YUYV inside the full-speed USB budget.
        self.control(0x00, 9, 1)
        self.control(0x01, 11, 3)
        self.write(0x05)
        state = self.read(0x03, 8)[0]
        if state == 4:
            self.write(0x04)
            time.sleep(0.04)
            self.write(0xCE)
            self.write(0x05)
        if self.read(0x01, 8)[0] != 1:
            raise OSError("Обнаружена неподдерживаемая версия прошивки CPiA.")
        self.write(0x0A, 2)
        self.write(0x04)
        time.sleep(0.04)
        status = self.read(0x03, 8)
        if status[0] != 3 or status[3]:
            raise OSError(f"QX3 не смог перейти в режим съёмки (статус {status.hex()}).")
        for command, args in (
            (0xC3, (1,)), (0xCA, (0, 0)), (0xA3, (50, 48, 50)),
            (0xC8, (1, 1, 0)), (0xC9, (0, 44, 0, 72)), (0xCC, (6, 6)),
            (0x26, (0,)), (0xA6, (2,)), (0xA7, (3, 1)),
            (0xA9, (24, 22, 36, 52)), (0xAA, (0,)), (0xAB, (20, 24, 26, 26)),
        ):
            self.write(command, *args)
        self.write(0xA4, 4, 1, 1, 1, bytes((0, 0, 185, 0, 220, 214, 214, 230)))
        self.write(0xA4, 0, 2, 0, 0, bytes((0, 0, 185, 0, 0, 0, 0, 0)))
        self.set_lights(False, False)
        self.write(0xC4, 0, 120)
        for _ in range(TRANSFER_COUNT):
            self.queue_iso()

    def set_lights(self, lower, upper):
        self.write(0x22, 0x90, 0x8F, 0x50)
        self.write(0x24, 2, 0, 0xE0 | (0 if lower else 2) | (0 if upper else 8))

    def set_brightness(self, brightness):
        self.write(0xA3, brightness, 48, 50)

    def shutter_pressed(self):
        down = not (self.read(0x23, 4)[1] & 2)
        pressed = down and not self.shutter_down
        self.shutter_down = down
        if not down:
            return False
        self.write(0x24, 3, 0xDF, 0xDF)
        self.write(0x24, 3, 0xFF, 0xFF)
        return pressed

    def queue_iso(self):
        descriptors = b"".join(ISO.pack(index * PACKET_SIZE, PACKET_SIZE, 0, 0)
                               for index in range(PACKETS_PER_TRANSFER))
        sequence = self.submit(1, ENDPOINT, 2, PACKET_SIZE * PACKETS_PER_TRANSFER,
                               PACKETS_PER_TRANSFER, data=descriptors)
        self.iso_pending.add(sequence)

    def consume_iso(self, data, descriptors):
        offset = 0
        for _, _, length, status in ISO.iter_unpack(descriptors):
            if not 0 <= length <= len(data) - offset:
                raise OSError("Получен некорректный USB-пакет QX3.")
            packet = data[offset:offset + length]
            offset += length
            if status:
                self.image.clear()
                continue
            if len(packet) >= 64 and packet.startswith(b"\x19\x68") and packet[24:28] == bytes((0, 44, 0, 72)):
                if self.image.endswith(b"\xff" * 4):
                    frame = decode_frame(self.image)
                    if frame is not None:
                        self.frames.append(frame)
                self.image = bytearray(packet)
            elif self.image:
                self.image.extend(packet)
                if len(self.image) > 262144:
                    self.image.clear()


def decode_frame(data):
    if data[16:19] != b"\x01\x01\x00" or data[28]:
        return None
    raw = bytearray()
    offset = 64
    line_size = WIDTH * 2 + 1
    for _ in range(HEIGHT):
        if len(data) < offset + line_size + 2:
            return None
        length = data[offset] | (data[offset + 1] << 8)
        begin = offset + 2
        offset = begin + length
        if length != line_size or data[offset - 1] != 0xFD:
            return None
        raw += data[begin:offset - 1]
    y = Image.frombytes("L", (WIDTH, HEIGHT), bytes(raw[0::2]))
    u = Image.frombytes("L", (WIDTH // 2, HEIGHT), bytes(raw[1::4]))
    v = Image.frombytes("L", (WIDTH // 2, HEIGHT), bytes(raw[3::4]))
    return Image.merge("YCbCr", (y, u.resize(y.size), v.resize(y.size))).convert("RGB").tobytes()


class Capture:
    def __init__(self, frames, events):
        self.frames = frames
        self.events = events
        self.controls = queue.SimpleQueue()
        self.stopping = threading.Event()
        self.worker = threading.Thread(target=self.run, daemon=True)
        self.worker.start()

    def stop(self):
        self.stopping.set()

    def set_lights(self, lower, upper, brightness):
        self.controls.put(("lights", (lower, upper), brightness))

    def set_brightness(self, brightness):
        self.controls.put(("brightness", None, brightness))

    def run(self):
        try:
            with UsbCamera() as camera:
                camera.initialize()
                last_frame = last_shutter_poll = time.monotonic()
                while not self.stopping.is_set():
                    camera.response()
                    now = time.monotonic()
                    if camera.frames:
                        self.frames.append(camera.frames[-1])
                        camera.frames.clear()
                        last_frame = now
                    if now - last_frame > 7:
                        raise OSError("QX3 не передаёт кадры. Переподключите микроскоп.")
                    if now - last_shutter_poll > 0.17:
                        if camera.shutter_pressed():
                            self.events.put(("shot", None))
                        last_shutter_poll = now
                    try:
                        event, lights, brightness = self.controls.get_nowait()
                    except queue.Empty:
                        continue
                    if lights is not None:
                        camera.set_lights(*lights)
                    camera.set_brightness(brightness)
                    self.events.put((event, (lights, brightness) if lights is not None else brightness))
        except OSError as error:
            if not self.stopping.is_set():
                self.events.put(("error", str(error)))
